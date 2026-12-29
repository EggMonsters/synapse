"""Lightweight Telemetry, Real Analytics, Experiment Store, Optimization Advisor, and Exporter.

Pure Python 3.12 stdlib + SQLite only.
Design invariants:
- Never stores API keys, raw secrets, or raw full prompts/outputs in telemetry_records or exports.
- Never blocks model dispatch (async queue + daemon batch writer using SQLite executemany).
- Strictly separates real measured metrics, proxy metrics, and unavailable (None) metrics.
- Gracefully handles older databases missing optional V2 tables or columns.
"""

import csv
import io
import ipaddress
import json
import os
import queue
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

TELEMETRY_COLUMNS = (
    "ts",
    "event_type",
    "project",
    "task_id",
    "parent_id",
    "attempt_no",
    "worker",
    "model",
    "revision",
    "kind",
    "strategy",
    "strategy_mode",
    "experiment",
    "duration_ms",
    "queue_wait_ms",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "jev_used",
    "jev_ms",
    "tests_passed",
    "tests_total",
    "lines_changed",
    "progress_detected",
    "high_end_ai",
    "cache_hit",
    "status",
    "error_type",
)

_STR_LIMITS = {
    "ts": 48,
    "event_type": 64,
    "project": 120,
    "worker": 64,
    "model": 160,
    "revision": 64,
    "kind": 32,
    "strategy": 64,
    "strategy_mode": 32,
    "experiment": 120,
    "status": 32,
    "error_type": 64,
}

_INT_FIELDS = frozenset({
    "task_id",
    "parent_id",
    "attempt_no",
    "duration_ms",
    "queue_wait_ms",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "jev_used",
    "jev_ms",
    "tests_passed",
    "tests_total",
    "lines_changed",
    "progress_detected",
    "high_end_ai",
    "cache_hit",
})

_BOOL_INT_FIELDS = frozenset({
    "jev_used",
    "progress_detected",
    "high_end_ai",
    "cache_hit",
})

_NONNEG_INT_FIELDS = frozenset({
    "attempt_no",
    "duration_ms",
    "queue_wait_ms",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "jev_ms",
    "tests_passed",
    "tests_total",
    "lines_changed",
})

_SECRET_KEY_NAMES = frozenset({
    "api_key",
    "apikey",
    "secret",
    "key",
    "password",
    "passwd",
    "authorization",
    "bearer",
    "access_token",
    "refresh_token",
    "private_key",
    "client_secret",
    "credential",
    "credentials",
    "cookie",
})

_RAW_TEXT_KEY_NAMES = frozenset({
    "prompt",
    "raw_prompt",
    "system_prompt",
    "output",
    "raw_output",
    "context",
    "messages",
    "evidence",
})

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED_KEY]"),
    (
        re.compile(r"(?i)(api[_-]?key|secret|password|passwd|access[_-]?token|authorization)\s*([:=])\s*['\"]?[^\s'\",;]{6,}['\"]?"),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
)

_JEV_USED_RE = re.compile(r"(?:预分析|同步分类)\s+(\d+)\s*ms")
_JEV_FALLBACK_MS_RE = re.compile(r"(\d+)\s*ms[，,]\s*回退\s*Python")

GRANULARITY_BUCKETS = (
    ("<1K", 0, 999),
    ("1K-4K", 1000, 3999),
    ("4K-12K", 4000, 12000),
    (">12K", 12001, None),
)

_INSERT_TELEMETRY_SQL = (
    f"INSERT INTO telemetry_records ({','.join(TELEMETRY_COLUMNS)}) "
    f"VALUES ({','.join('?' for _ in TELEMETRY_COLUMNS)})"
)

METRIC_DEFINITIONS = {
    "overview.first_pass_rate": {
        "formula": "非重试根任务通过数 / 已决根任务数（parent IS NULL，且在 attempts 表存在时要求尝试次数 <= 1；已决 = passed + failed）",
        "source": "tasks (+ 可选 attempts)",
        "kind": "measured",
    },
    "overview.final_pass_rate": {
        "formula": "passed / (passed + failed)",
        "source": "tasks",
        "kind": "measured",
    },
    "overview.local_independent_rate": {
        "formula": "本机回环 Worker 通过任务数 / 总通过任务数",
        "source": "tasks + configuration",
        "kind": "measured",
    },
    "overview.total_local_runtime_ms": {
        "formula": "sum(ms)（仅统计本机回环 Worker 且非 cache_hit 的已执行任务）",
        "source": "tasks",
        "kind": "measured",
    },
    "overview.high_end_ai_calls": {
        "formula": "远端 API Worker 执行次数 + escalations 工单数（open + resolved）+ telemetry_records 中未重叠的 high_end_ai=1 记录数",
        "source": "tasks + 可选 escalations + 可选 telemetry_records",
        "kind": "proxy",
        "note": "代理指标：反映 Synapse 内发生的远端模型调用与升级求助次数，不包含用户在宿主侧的外部人工交互",
    },
    "models.avg_tokens_per_sec": {
        "formula": "sum(tokens) / (sum(ms) / 1000)（仅统计非 cache_hit 且 tokens>0、ms>0 的样本；不可测时为 None）",
        "source": "tasks",
        "kind": "measured",
    },
    "models.avg_context_utilization": {
        "formula": "avg(prompt_tokens / context_window)（仅在配置或运行时已知 context_window 且有真实 prompt_tokens 样本时计算，否则为 None）",
        "source": "tasks + configuration / context_windows",
        "kind": "measured",
    },
    "granularity.buckets": {
        "formula": "按 len(prompt) + len(context) 分为 <1K / 1K-4K / 4K-12K / >12K 字符桶，统计每桶通过率与平均耗时",
        "source": "tasks",
        "kind": "measured",
    },
    "planning.ready_vs_blocked": {
        "formula": "ready_buffer = 无未通过前置依赖的 queued 任务数；blocked_tasks = 存在未通过 depends_on 的 queued 任务数",
        "source": "tasks (+ 可选 plans / plan_requests)",
        "kind": "measured",
    },
    "scheduling_jev.jev_avg_ms": {
        "formula": "从 tasks.reason（如“预分析 3031ms”“同步分类 245ms”）及 telemetry_records.jev_ms 提取的真实耗时均值",
        "source": "tasks.reason + 可选 telemetry_records",
        "kind": "measured",
    },
    "scheduling_jev.queue_wait_ms": {
        "formula": "avg(telemetry_records.queue_wait_ms)（无采样时返回 None，不用 updated-created 估算）",
        "source": "telemetry_records",
        "kind": "measured",
    },
    "solver.avg_attempts_per_solved_task": {
        "formula": "已通过任务的总尝试次数均值（仅当 attempts 表存在且有已通过任务时计算，否则为 None）",
        "source": "attempts + tasks",
        "kind": "measured",
    },
    "caching.kv_prefix_cache": {
        "formula": "sum(cached_tokens) / sum(prompt_tokens)（仅统计服务端真实返回 prompt_tokens>0 且 0<=cached_tokens<=prompt_tokens 的样本）",
        "source": "tasks (+ 可选 telemetry_records)",
        "kind": "measured",
    },
    "caching.decision_cache_hits": {
        "formula": "tasks.reason 中命中“已验收分类缓存”或“相似任务决策缓存”的任务计数",
        "source": "tasks.reason",
        "kind": "measured",
    },
    "caching.artifact_cache_hits": {
        "formula": "tasks.cache_hit=1 的任务计数及 artifact_cache 表当前有效条数",
        "source": "tasks + artifact_cache",
        "kind": "measured",
    },
    "cost_and_budget.api_cost_usd": {
        "formula": "None（未配置单价，不估算）",
        "source": "unavailable",
        "kind": "unavailable",
    },
    "cost_and_budget.power_kwh": {
        "formula": "None（本机未接入功耗传感器）",
        "source": "unavailable",
        "kind": "unavailable",
    },
}


def now():
    """Return current UTC ISO-8601 timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def today_utc():
    """Return current UTC date string YYYY-MM-DD."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def is_loopback_url(url):
    """Return True if URL targets localhost / loopback interface."""
    host = (urlsplit(url or "").hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def redact_text(value, max_len=None):
    """Redact API keys, credentials, and control characters from a string."""
    if value is None:
        return ""
    text = str(value)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if max_len is not None and len(text) > max_len:
        if max_len <= 3:
            text = text[:max_len]
        else:
            text = text[: max_len - 3] + "..."
    return text


def sanitize_payload(obj, *, strip_raw_text=True, max_str_len=1000, _depth=0):
    """Recursively redact secrets (and optionally strip raw prompt/output fields)."""
    if _depth > 8:
        return "[TRUNCATED]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return redact_text(obj, max_len=max_str_len)
    if isinstance(obj, (list, tuple)):
        return [
            sanitize_payload(item, strip_raw_text=strip_raw_text, max_str_len=max_str_len, _depth=_depth + 1)
            for item in obj
        ]
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            key_str = str(k)
            key_low = key_str.strip().lower()
            if key_low in _SECRET_KEY_NAMES or any(tok in key_low for tok in ("api_key", "apikey", "secret", "password", "passwd", "private_key")):
                cleaned[key_str] = "[REDACTED]"
                continue
            if strip_raw_text and key_low in _RAW_TEXT_KEY_NAMES:
                continue
            cleaned[key_str] = sanitize_payload(
                v, strip_raw_text=strip_raw_text, max_str_len=max_str_len, _depth=_depth + 1
            )
        return cleaned
    return redact_text(str(obj), max_len=max_str_len)


def _coerce_int(value, *, bool_int=False, nonneg=False):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if bool_int:
        if isinstance(value, (int, float)):
            return 1 if value else 0
        low = str(value).strip().lower()
        if low in ("1", "true", "yes"):
            return 1
        if low in ("0", "false", "no"):
            return 0
        return None
    try:
        ival = int(value)
    except (TypeError, ValueError):
        return None
    if nonneg and ival < 0:
        return 0
    return ival


def sanitize_record(record_dict):
    """Return a privacy-safe telemetry dict restricted strictly to TELEMETRY_COLUMNS.

    Any disallowed keys (e.g. prompt, output, context, api_key, secret) are dropped.
    String fields are secret-redacted and length-bounded.
    """
    if not isinstance(record_dict, dict):
        raise ValueError("telemetry record 必须是 dict")
    cleaned = {}
    for col in TELEMETRY_COLUMNS:
        raw = record_dict.get(col)
        if col == "ts":
            cleaned[col] = redact_text(raw, max_len=_STR_LIMITS["ts"]) if raw else now()
        elif col in _INT_FIELDS:
            cleaned[col] = _coerce_int(
                raw,
                bool_int=(col in _BOOL_INT_FIELDS),
                nonneg=(col in _NONNEG_INT_FIELDS),
            )
        else:
            if raw is None:
                cleaned[col] = None
            else:
                cleaned[col] = redact_text(raw, max_len=_STR_LIMITS.get(col, 64))
    return cleaned


def init(db):
    """Initialize telemetry_records and experiments tables plus lightweight indexes."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS telemetry_records (
            id INTEGER PRIMARY KEY,
            ts TEXT,
            event_type TEXT,
            project TEXT,
            task_id INTEGER,
            parent_id INTEGER,
            attempt_no INTEGER,
            worker TEXT,
            model TEXT,
            revision TEXT,
            kind TEXT,
            strategy TEXT,
            strategy_mode TEXT,
            experiment TEXT,
            duration_ms INTEGER,
            queue_wait_ms INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cached_tokens INTEGER,
            jev_used INTEGER,
            jev_ms INTEGER,
            tests_passed INTEGER,
            tests_total INTEGER,
            lines_changed INTEGER,
            progress_detected INTEGER,
            high_end_ai INTEGER,
            cache_hit INTEGER,
            status TEXT,
            error_type TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS experiments (
            id INTEGER PRIMARY KEY,
            name TEXT,
            kind TEXT,
            summary TEXT,
            payload TEXT,
            created TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_ts ON telemetry_records(ts)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_task ON telemetry_records(task_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_project_ts ON telemetry_records(project, ts)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_experiment ON telemetry_records(experiment)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_experiments_created ON experiments(created)")


def _table_exists(db, name):
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _fetch_dicts(db, sql, params=()):
    cur = db.execute(sql, params)
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _parse_ts(value):
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_json_list(value):
    if isinstance(value, list):
        return value
    if not value or not isinstance(value, str):
        return []
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except ValueError:
        return []


def prune(db, keep_days=90, max_rows=50000):
    """Prune old or overflowing rows from telemetry_records."""
    if not _table_exists(db, "telemetry_records"):
        return {"deleted_age": 0, "deleted_overflow": 0, "deleted_total": 0, "remaining": 0}
    deleted_age = 0
    if keep_days is not None and keep_days >= 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(keep_days))).isoformat(timespec="milliseconds")
        deleted_age = db.execute(
            "DELETE FROM telemetry_records WHERE ts IS NOT NULL AND ts < ?",
            (cutoff,),
        ).rowcount
    deleted_overflow = 0
    total = int(db.execute("SELECT count(*) FROM telemetry_records").fetchone()[0])
    if max_rows is not None and max_rows >= 0 and total > int(max_rows):
        excess = total - int(max_rows)
        deleted_overflow = db.execute(
            """DELETE FROM telemetry_records WHERE id IN (
                   SELECT id FROM telemetry_records ORDER BY ts ASC, id ASC LIMIT ?
               )""",
            (excess,),
        ).rowcount
    remaining = int(db.execute("SELECT count(*) FROM telemetry_records").fetchone()[0])
    return {
        "deleted_age": deleted_age,
        "deleted_overflow": deleted_overflow,
        "deleted_total": deleted_age + deleted_overflow,
        "remaining": remaining,
    }


class TelemetryCollector:
    """Async low-overhead batch writer for telemetry_records.

    Uses a bounded queue (maxsize=2048) and a single daemon thread that flushes
    every `flush_interval` seconds (default 0.5s) or whenever >= `batch_size`
    records (default 32) are buffered, using a single SQLite `executemany`
    transaction so model dispatch is never blocked.
    """

    def __init__(self, db_path, flush_interval=0.5, batch_size=32, max_queue=2048, auto_start=True):
        self.db_path = str(db_path)
        self.flush_interval = max(0.02, float(flush_interval))
        self.batch_size = max(1, int(batch_size))
        self._queue = queue.Queue(maxsize=max(1, int(max_queue)))
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._ctrl_lock = threading.Lock()
        self._flush_waiters = []
        self._stopped_done = False
        self._started = False
        self._thread = None
        self.written = 0
        self.batches = 0
        self.dropped = 0
        self.errors = 0
        if auto_start:
            self.start()

    def start(self):
        """Start the background daemon batch-writer thread if not already running."""
        with self._ctrl_lock:
            if self._started:
                return
            self._stopping.clear()
            self._stopped_done = False
            self._thread = threading.Thread(
                target=self._run,
                name="synapse-telemetry",
                daemon=True,
            )
            self._started = True
            self._thread.start()

    def emit(self, record_dict):
        """Non-blocking enqueue of a sanitized telemetry record. Returns True if queued."""
        if self._stopping.is_set():
            return False
        if not self._started:
            self.start()
        cleaned = sanitize_record(record_dict)
        row = tuple(cleaned[col] for col in TELEMETRY_COLUMNS)
        try:
            self._queue.put_nowait(row)
        except queue.Full:
            with self._ctrl_lock:
                self.dropped += 1
            return False
        if self._queue.qsize() >= self.batch_size:
            self._wake.set()
        return True

    def flush(self, timeout=2.0):
        """Wait until all previously emitted records are committed to SQLite."""
        with self._ctrl_lock:
            if not self._started or self._stopped_done:
                return True
            ev = threading.Event()
            self._flush_waiters.append(ev)
            self._wake.set()
        return ev.wait(timeout=timeout)

    def stop(self, timeout=3.0):
        """Flush remaining buffered records and stop the background daemon thread."""
        with self._ctrl_lock:
            if not self._started:
                return True
            self._stopping.set()
            self._wake.set()
            th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        return th is None or not th.is_alive()

    def stats(self):
        """Return lightweight collector counters for diagnostics."""
        with self._ctrl_lock:
            return {
                "queued": self._queue.qsize(),
                "written": self.written,
                "batches": self.batches,
                "dropped": self.dropped,
                "errors": self.errors,
                "running": bool(self._thread and self._thread.is_alive()),
            }

    def _connect(self):
        use_uri = self.db_path.startswith("file:")
        conn = sqlite3.connect(self.db_path, timeout=10, uri=use_uri)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _write_batch(self, rows):
        if not rows:
            return
        last_exc = None
        for attempt in range(3):
            conn = None
            try:
                conn = self._connect()
                with conn:
                    init(conn)
                    conn.executemany(_INSERT_TELEMETRY_SQL, rows)
                with self._ctrl_lock:
                    self.written += len(rows)
                    self.batches += 1
                return
            except sqlite3.OperationalError as exc:
                last_exc = exc
                time.sleep(0.025 * (attempt + 1))
            except sqlite3.Error as exc:
                last_exc = exc
                break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
        if last_exc is not None:
            with self._ctrl_lock:
                self.errors += 1

    def _run(self):
        pending = []
        last_flush = time.monotonic()
        try:
            while True:
                self._wake.clear()
                with self._ctrl_lock:
                    waiters = self._flush_waiters[:]
                    self._flush_waiters.clear()
                stopping = self._stopping.is_set()

                if waiters or stopping:
                    while True:
                        try:
                            pending.append(self._queue.get_nowait())
                        except queue.Empty:
                            break
                else:
                    cap = max(self.batch_size * 4, 256)
                    while len(pending) < cap:
                        try:
                            pending.append(self._queue.get_nowait())
                        except queue.Empty:
                            break

                now_t = time.monotonic()
                should_flush = bool(pending) and (
                    len(pending) >= self.batch_size
                    or bool(waiters)
                    or stopping
                    or (now_t - last_flush) >= self.flush_interval
                )
                if should_flush:
                    self._write_batch(pending)
                    pending.clear()
                    last_flush = time.monotonic()

                for ev in waiters:
                    ev.set()

                if stopping and self._queue.empty() and not pending:
                    break

                with self._ctrl_lock:
                    has_waiters = bool(self._flush_waiters)
                if has_waiters or self._stopping.is_set() or self._queue.qsize() >= self.batch_size:
                    continue

                wait_s = self.flush_interval
                if pending:
                    wait_s = max(0.01, self.flush_interval - (time.monotonic() - last_flush))
                self._wake.wait(timeout=wait_s)
        finally:
            with self._ctrl_lock:
                self._stopped_done = True
                rem = self._flush_waiters[:]
                self._flush_waiters.clear()
            for ev in rem:
                ev.set()


def save_experiment(db, name, kind, payload, summary=""):
    """Persist a sanitized experiment/benchmark snapshot into the experiments table."""
    init(db)
    clean_name = redact_text(name, max_len=120)
    clean_kind = redact_text(kind, max_len=64)
    if not clean_name:
        raise ValueError("实验名称不能为空")
    if not clean_kind:
        raise ValueError("实验类型不能为空")

    parsed_payload = payload
    if isinstance(payload, str):
        try:
            parsed_payload = json.loads(payload)
        except ValueError:
            parsed_payload = {"note": payload}
    safe_payload = sanitize_payload(parsed_payload, strip_raw_text=True, max_str_len=1000)

    clean_summary = redact_text(summary, max_len=300) if summary else ""
    if not clean_summary and isinstance(safe_payload, dict):
        if isinstance(safe_payload.get("summary"), str) and safe_payload["summary"]:
            clean_summary = redact_text(safe_payload["summary"], max_len=300)
        else:
            parts = []
            for k, v in safe_payload.items():
                if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 40):
                    parts.append(f"{k}={v}")
                if len(parts) >= 5:
                    break
            clean_summary = ", ".join(parts)

    created = now()
    payload_json = json.dumps(safe_payload, ensure_ascii=False, sort_keys=True)
    cur = db.execute(
        """INSERT INTO experiments (name, kind, summary, payload, created)
           VALUES (?, ?, ?, ?, ?)""",
        (clean_name, clean_kind, clean_summary, payload_json, created),
    )
    return {
        "id": cur.lastrowid,
        "name": clean_name,
        "kind": clean_kind,
        "summary": clean_summary,
        "payload": safe_payload,
        "created": created,
    }


def list_experiments(db, limit=20, kind=None, name=None, cutoff_dt=None):
    """Return recent experiments from the experiments table (empty list if absent)."""
    if not _table_exists(db, "experiments"):
        return []
    rows = _fetch_dicts(db, "SELECT * FROM experiments ORDER BY id DESC")
    out = []
    for row in rows:
        if kind and row.get("kind") != kind:
            continue
        if name and row.get("name") != name:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(row.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        raw_payload = row.get("payload")
        try:
            parsed = json.loads(raw_payload) if isinstance(raw_payload, str) and raw_payload else {}
        except ValueError:
            parsed = {"raw": redact_text(raw_payload, max_len=400)}
        out.append({
            "id": row.get("id"),
            "name": row.get("name") or "",
            "kind": row.get("kind") or "",
            "summary": row.get("summary") or "",
            "payload": sanitize_payload(parsed, strip_raw_text=True, max_str_len=1000),
            "created": row.get("created") or "",
        })
        if limit and len(out) >= limit:
            break
    return out


def _load_provider_meta(db):
    """Read non-secret provider metadata (URLs, context_limit, daily_budget) if configuration exists."""
    base = os.getenv("SYNAPSE_MODEL_URL", "").rstrip("/")
    meta = {
        "local": {
            "url": base,
            "is_local": is_loopback_url(base) if base else True,
            "context_limit": 0,
            "daily_budget": 0,
        }
    }
    if not _table_exists(db, "configuration"):
        return meta
    row = db.execute("SELECT data FROM configuration WHERE id=1").fetchone()
    if not row or not row[0]:
        return meta
    try:
        cfg = json.loads(row[0])
    except ValueError:
        return meta
    if not isinstance(cfg, dict):
        return meta
    limits = cfg.get("limits") if isinstance(cfg.get("limits"), dict) else {}
    local_lim = limits.get("local") if isinstance(limits.get("local"), dict) else {}
    meta["local"]["context_limit"] = int(local_lim.get("context_limit") or 0)
    meta["local"]["daily_budget"] = int(local_lim.get("daily_budget") or 0)

    custom = cfg.get("custom") if isinstance(cfg.get("custom"), dict) else {}
    for wid, entry in custom.items():
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "")
        lim = limits.get(wid) if isinstance(limits.get(wid), dict) else {}
        meta[wid] = {
            "url": url,
            "is_local": is_loopback_url(url) if url else False,
            "context_limit": int(lim.get("context_limit") or 0),
            "daily_budget": int(lim.get("daily_budget") or 0),
        }
    return meta


def _is_local_worker(worker_id, revision, provider_meta):
    wid = worker_id or "local"
    if wid in provider_meta:
        return bool(provider_meta[wid]["is_local"])
    if wid == "local" or revision == "local":
        return True
    return False


def _normalize_filters(filters):
    f = filters if isinstance(filters, dict) else {}
    out = {}
    for key in ("project", "model", "kind", "strategy", "experiment"):
        val = f.get(key)
        if isinstance(val, str):
            val = val.strip()
            if val and val.lower() != "all":
                out[key] = val
    days = f.get("days")
    if days is not None and days != "":
        try:
            d = int(days)
            if d > 0:
                out["days"] = d
        except (TypeError, ValueError):
            pass
    return out


def _classify_reason(reason):
    """Parse tasks.reason for Jev usage/fallback/latency and decision cache hits."""
    text = reason or ""
    first_seg = text.split(" · ")[0].strip() if text else ""
    decision_exact = "已验收分类缓存" in text
    decision_sim = "相似任务决策缓存" in text
    cache_reorder = "缓存亲和调度" in text

    jev_used = False
    jev_fallback = False
    jev_ms = None
    fallback_reason = None

    if "回退 Python" in text:
        jev_fallback = True
        m_fb = _JEV_FALLBACK_MS_RE.search(text)
        if m_fb:
            parsed_ms = int(m_fb.group(1))
            # Circuit-breaker / busy short-circuits return 0ms without calling Jev.
            if parsed_ms > 0:
                jev_ms = parsed_ms
        if "预分析未就绪" in text:
            fallback_reason = "预分析未就绪"
        elif "决策超时" in text:
            fallback_reason = "决策超时"
        elif "置信度不足" in text:
            fallback_reason = "置信度不足"
        elif "决策接口异常" in text:
            fallback_reason = "决策接口异常"
        elif "熔断" in text or "决策模型忙" in text:
            fallback_reason = "熔断或忙"
        elif "配置不可用" in text:
            fallback_reason = "配置不可用"
        else:
            fallback_reason = "其他回退"
    else:
        m_used = _JEV_USED_RE.search(first_seg) or _JEV_USED_RE.search(text)
        if m_used:
            jev_used = True
            jev_ms = int(m_used.group(1))

    return {
        "decision_exact": decision_exact,
        "decision_sim": decision_sim,
        "cache_reorder": cache_reorder,
        "jev_used": jev_used,
        "jev_fallback": jev_fallback,
        "jev_ms": jev_ms,
        "fallback_reason": fallback_reason,
    }


def _granularity_bucket(char_count):
    for label, lo, hi in GRANULARITY_BUCKETS:
        if hi is None:
            if char_count >= lo:
                return label
        elif lo <= char_count <= hi:
            return label
    return ">12K"


def _compute_split_depths(all_tasks_by_id, target_tasks):
    """Compute parent-chain depth per task with cycle protection."""
    cache = {}

    def depth_of(tid):
        if tid in cache:
            return cache[tid]
        seen = set()
        cur = tid
        depth = 0
        while cur is not None and cur not in seen:
            seen.add(cur)
            row = all_tasks_by_id.get(cur)
            if not row:
                break
            parent = row.get("parent")
            if parent is None:
                break
            depth += 1
            cur = parent
        cache[tid] = depth
        return depth

    depths = [depth_of(t.get("id")) for t in target_tasks]
    subtask_depths = [d for d in depths if d > 0]
    if not target_tasks:
        return {"subtask_count": 0, "max_split_depth": None, "avg_split_depth": None}
    return {
        "subtask_count": len(subtask_depths),
        "max_split_depth": max(depths) if depths else 0,
        "avg_split_depth": round(sum(subtask_depths) / len(subtask_depths), 2) if subtask_depths else None,
    }


def generate_recommendations(analytics):
    """Read-only Optimization Advisor: conservative, sample-guarded Chinese suggestions.

    Never mutates any database table or configuration. Every suggestion explicitly
    includes `sample_count`, `caveat`, and `read_only: True`.
    """
    recs = []
    overview = analytics.get("overview") or {}
    granularity = analytics.get("granularity") or {}
    scheduling = analytics.get("scheduling_jev") or {}
    solver = analytics.get("solver") or {}
    caching = analytics.get("caching") or {}
    cost = analytics.get("cost_and_budget") or {}
    planning = analytics.get("planning") or {}
    models_sec = analytics.get("models") or {}

    decided = int(overview.get("decided") or 0)
    total_tasks = int(overview.get("total_tasks") or 0)

    # 1. Operational budget alerts (valid even with small task counts)
    for u in cost.get("today_worker_usage") or []:
        budget = int(u.get("daily_budget") or 0)
        util = u.get("budget_utilization")
        if budget > 0 and util is not None and util >= 0.80:
            recs.append({
                "id": f"budget_near_limit_{u['worker']}",
                "category": "cost_and_budget",
                "severity": "warning",
                "title": f"Worker「{u['worker']}」今日 Token 预算使用率已达 {util:.0%}",
                "suggestion": "建议留意今日剩余预算配额，可将常规任务优先留给本机回环模型执行，或按需手动调整该 Worker 的日预算。",
                "sample_count": int(u.get("calls") or 0),
                "caveat": f"基于今日 {u.get('calls', 0)} 次调用记录；本建议为只读提示，不会自动更改配置。",
                "read_only": True,
            })

    # 2. Planning queue all blocked alert
    ready_buf = int(planning.get("ready_buffer") or 0)
    blocked = int(planning.get("blocked_tasks") or 0)
    if blocked > 0 and ready_buf == 0:
        recs.append({
            "id": "planning_queue_blocked",
            "category": "planning",
            "severity": "warning",
            "title": f"当前 {blocked} 个排队任务全部被前置依赖阻塞",
            "suggestion": "建议优先验收处于 review 状态的上游依赖任务，或核查已失败/暂停的前置任务是否需要重试或拆分。",
            "sample_count": blocked,
            "caveat": f"基于当前队列中 {blocked} 个受阻塞任务快照；不会自动修改依赖关系。",
            "read_only": True,
        })

    # 3. Sample guard for statistical tuning suggestions
    if decided < 5:
        recs.append({
            "id": "insufficient_samples",
            "category": "general",
            "severity": "info",
            "title": f"已验收样本偏少（n={decided}），暂不输出激进调优建议",
            "suggestion": "建议在当前配置下继续积累至少 5-10 条经过真实测试验收的任务样本，再评估任务粒度、推理强度与调度模式调整。",
            "sample_count": decided,
            "caveat": f"当前筛选条件下共有 {total_tasks} 条任务，其中已决（passed+failed）仅 {decided} 条，小样本波动较大。",
            "read_only": True,
        })
        return recs

    # 4. Granularity empirical comparison (local tasks)
    buckets = {b["bucket"]: b for b in (granularity.get("buckets") or [])}
    large_b = buckets.get(">12K")
    small_candidates = [
        buckets[k] for k in ("<1K", "1K-4K", "4K-12K")
        if k in buckets and (buckets[k].get("local_decided_n") or 0) >= 3 and buckets[k].get("local_pass_rate") is not None
    ]
    if large_b and (large_b.get("local_decided_n") or 0) >= 3 and large_b.get("local_pass_rate") is not None and small_candidates:
        best_small = max(small_candidates, key=lambda b: b["local_pass_rate"])
        gap = best_small["local_pass_rate"] - large_b["local_pass_rate"]
        if gap >= 0.15:
            n_pair = large_b["local_decided_n"] + best_small["local_decided_n"]
            recs.append({
                "id": "granularity_split_large",
                "category": "granularity",
                "severity": "action",
                "title": f">12K 字符大任务本机通过率显著偏低（{large_b['local_pass_rate']:.0%} vs {best_small['bucket']} 的 {best_small['local_pass_rate']:.0%}）",
                "suggestion": f"建议将超过 12K 字符的本机任务拆分为 {best_small['bucket']} 字符粒度的原子子任务，或使用 --read-file 行范围与 --target-fn 精简上下文。",
                "sample_count": n_pair,
                "caveat": f"对比样本量：>12K 桶 n={large_b['local_decided_n']}，{best_small['bucket']} 桶 n={best_small['local_decided_n']}；大任务本身可能对应更高复杂度，请结合具体代码模块判断。",
                "read_only": True,
            })

    # 5. Jev fallback rate / latency
    jev_n = int(scheduling.get("jev_decision_n") or 0)
    jev_fb_rate = scheduling.get("jev_fallback_rate")
    jev_avg_ms = scheduling.get("jev_avg_ms")
    jev_lat_n = int(scheduling.get("jev_latency_n") or 0)
    if jev_n >= 3 and jev_fb_rate is not None and jev_fb_rate >= 0.40:
        recs.append({
            "id": "jev_high_fallback",
            "category": "scheduling_jev",
            "severity": "warning",
            "title": f"Jev 决策回退率偏高（{jev_fb_rate:.0%}，n={jev_n}）",
            "suggestion": "建议核查决策端点响应延迟与超时阈值；若任务大多已显式指定 --kind 或关键词明确，可评估改用 rules 模式减少调度抖动。",
            "sample_count": jev_n,
            "caveat": f"基于 {jev_n} 次 Jev 调度记录统计；对隐式、语义模糊的任务 Jev 仍可能比规则分类更准确，请按需手工切换。",
            "read_only": True,
        })
    elif jev_lat_n >= 3 and jev_avg_ms is not None and jev_avg_ms >= 3500:
        recs.append({
            "id": "jev_high_latency",
            "category": "scheduling_jev",
            "severity": "info",
            "title": f"Jev 平均决策耗时较高（{jev_avg_ms:.0f}ms，n={jev_lat_n}）",
            "suggestion": "建议优先使用 async 预分析模式以掩盖 Jev 耗时，并检查 CPU 资源争用情况。",
            "sample_count": jev_lat_n,
            "caveat": f"基于 {jev_lat_n} 条可测量耗时样本；仅作观测参考，不自动更改调度模式。",
            "read_only": True,
        })

    # 6. KV Prefix Cache hit rate
    kv = caching.get("kv_prefix_cache") or {}
    kv_n = int(kv.get("n") or 0)
    kv_rate = kv.get("hit_rate")
    if kv_n >= 4 and kv_rate is not None and kv_rate < 0.25:
        recs.append({
            "id": "kv_prefix_cache_low",
            "category": "caching",
            "severity": "info",
            "title": f"KV Prefix Cache 实测命中率偏低（{kv_rate:.1%}，n={kv_n}）",
            "suggestion": "建议同模块任务集中提交并复用一致的共享只读 --file 上下文，减少前缀变动；同时确认模型后端已启用前缀缓存。",
            "sample_count": kv_n,
            "caveat": f"基于 {kv_n} 条服务端真实返回 cached_tokens 的样本；不同推理引擎或并发槽位策略会影响前缀命中率。",
            "read_only": True,
        })

    # 7. Solver loop guard & strategy comparison
    lg = solver.get("loop_guard_triggers")
    if lg is not None and lg >= 2:
        recs.append({
            "id": "solver_loop_guard_frequent",
            "category": "solver",
            "severity": "warning",
            "title": f"Loop Guard 已触发 {lg} 次（检测到重复错误或停滞）",
            "suggestion": "建议复盘高频错误类型，为复杂任务补充可运行的 --test-cmd 与更具体的验收标准，或在拆分阶段降低单任务复杂度。",
            "sample_count": int(solver.get("total_attempts") or lg),
            "caveat": f"基于 {solver.get('total_attempts') or lg} 条求解/事件记录；Loop Guard 触发本身说明防空转机制生效，但提示任务规格或策略有优化空间。",
            "read_only": True,
        })

    esc_rate = solver.get("escalation_rate")
    esc_n = int(solver.get("escalation_n") or 0)
    if esc_n >= 5 and esc_rate is not None and esc_rate >= 0.30:
        recs.append({
            "id": "solver_high_escalation",
            "category": "solver",
            "severity": "warning",
            "title": f"任务升级率偏高（{esc_rate:.0%}，n={esc_n}）",
            "suggestion": "建议检查升级工单中的共性阻塞原因，考虑在规划阶段补充接口契约与最小复现用例，减少本地反复试错后的升级成本。",
            "sample_count": esc_n,
            "caveat": f"基于筛选范围内 {esc_n} 条任务统计；升级率受任务难度分布影响。",
            "read_only": True,
        })

    strat_items = [
        s for s in (solver.get("by_strategy") or [])
        if (s.get("decided_n") or 0) >= 3 and s.get("success_rate") is not None
    ]
    if len(strat_items) >= 2:
        best_s = max(strat_items, key=lambda s: s["success_rate"])
        worst_s = min(strat_items, key=lambda s: s["success_rate"])
        if best_s["success_rate"] - worst_s["success_rate"] >= 0.25:
            recs.append({
                "id": "solver_strategy_contrast",
                "category": "solver",
                "severity": "info",
                "title": f"策略「{best_s['strategy']}」成功率高于「{worst_s['strategy']}」（{best_s['success_rate']:.0%} vs {worst_s['success_rate']:.0%}）",
                "suggestion": f"在同类错误复现场景中，可优先参考「{best_s['strategy']}」策略的提示与验收组织方式。",
                "sample_count": best_s["decided_n"] + worst_s["decided_n"],
                "caveat": f"样本量：{best_s['strategy']} n={best_s['decided_n']}，{worst_s['strategy']} n={worst_s['decided_n']}；不同策略通常在不同重试轮次触发，存在任务难度选择偏差。",
                "read_only": True,
            })

    # 8. Model context utilization & low pass rate
    for m in models_sec.get("items") or []:
        ctx_n = int(m.get("context_utilization_n") or 0)
        ctx_u = m.get("avg_context_utilization")
        if ctx_n >= 3 and ctx_u is not None and ctx_u >= 0.80:
            recs.append({
                "id": f"model_context_pressure_{m['worker']}_{m['model']}",
                "category": "models",
                "severity": "warning",
                "title": f"模型「{m['model']}」平均上下文占用率达 {ctx_u:.0%}（n={ctx_n}）",
                "suggestion": "接近上下文窗口上限可能导致截断或推理质量下降，建议收窄 --read-file 行范围或按模块拆分任务。",
                "sample_count": ctx_n,
                "caveat": f"基于 {ctx_n} 条带真实 prompt_tokens 的样本（窗口={m.get('context_window')}）。",
                "read_only": True,
            })
        dec_m = int(m.get("decided_n") or 0)
        fpr_m = m.get("final_pass_rate")
        if dec_m >= 5 and fpr_m is not None and fpr_m < 0.50:
            recs.append({
                "id": f"model_low_pass_{m['worker']}_{m['model']}",
                "category": "models",
                "severity": "warning",
                "title": f"模型「{m['model']}」（{m['worker']}）最终通过率偏低（{fpr_m:.0%}，n={dec_m}）",
                "suggestion": "建议复查该模型承担的任务粒度与推理强度配置，或针对高风险/大跨度任务先执行 plan 拆分。",
                "sample_count": dec_m,
                "caveat": f"基于 {dec_m} 条已决样本；可能受近期集中调试难任务影响，请人工核对后再决定是否调整配置。",
                "read_only": True,
            })

    if not recs:
        recs.append({
            "id": "healthy_baseline",
            "category": "general",
            "severity": "info",
            "title": f"当前指标运行平稳（已决样本 n={decided}）",
            "suggestion": "暂未发现显著瓶颈，建议保持当前只读观测并继续沉淀已验收样本以扩展基线覆盖面。",
            "sample_count": decided,
            "caveat": f"基于当前筛选条件下 {decided} 条已决任务评估；未自动修改任何配置。",
            "read_only": True,
        })

    return recs


def _load_filtered_dataset(db, filters=None):
    """Load and filter tables safely, tolerating missing optional tables/columns."""
    nf = _normalize_filters(filters)
    cutoff_dt = None
    cutoff_day = None
    if "days" in nf:
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=nf["days"])
        cutoff_day = cutoff_dt.strftime("%Y-%m-%d")

    table_names = (
        "tasks",
        "worker_usage",
        "artifact_cache",
        "attempts",
        "escalations",
        "plans",
        "plan_requests",
        "events",
        "telemetry_records",
        "experiments",
        "configuration",
    )
    exists = {name: _table_exists(db, name) for name in table_names}
    provider_meta = _load_provider_meta(db)

    all_tasks = _fetch_dicts(db, "SELECT * FROM tasks ORDER BY id ASC") if exists["tasks"] else []
    all_tasks_by_id = {t.get("id"): t for t in all_tasks}

    all_attempts = _fetch_dicts(db, "SELECT * FROM attempts ORDER BY id ASC") if exists["attempts"] else []
    all_tel = _fetch_dicts(db, "SELECT * FROM telemetry_records ORDER BY id ASC") if exists["telemetry_records"] else []
    all_escalations = _fetch_dicts(db, "SELECT * FROM escalations ORDER BY id ASC") if exists["escalations"] else []
    all_plans = _fetch_dicts(db, "SELECT * FROM plans ORDER BY id ASC") if exists["plans"] else []
    all_plan_reqs = _fetch_dicts(db, "SELECT * FROM plan_requests ORDER BY id ASC") if exists["plan_requests"] else []
    all_events = _fetch_dicts(db, "SELECT * FROM events ORDER BY id ASC") if exists["events"] else []
    all_usage = _fetch_dicts(db, "SELECT * FROM worker_usage ORDER BY day DESC, worker ASC") if exists["worker_usage"] else []
    all_artifacts = _fetch_dicts(db, "SELECT * FROM artifact_cache ORDER BY created DESC") if exists["artifact_cache"] else []

    # Task ID sets constrained by strategy / experiment filters (which live in attempts / telemetry_records)
    allowed_task_ids = None
    if "strategy" in nf:
        s_val = nf["strategy"]
        matched = set()
        for a in all_attempts:
            if a.get("strategy") == s_val and a.get("task_id") is not None:
                matched.add(a["task_id"])
        for r in all_tel:
            if r.get("strategy") == s_val and r.get("task_id") is not None:
                matched.add(r["task_id"])
        allowed_task_ids = matched

    if "experiment" in nf:
        e_val = nf["experiment"]
        matched = {
            r["task_id"]
            for r in all_tel
            if r.get("experiment") == e_val and r.get("task_id") is not None
        }
        allowed_task_ids = matched if allowed_task_ids is None else (allowed_task_ids & matched)

    tasks = []
    for t in all_tasks:
        if "project" in nf and (t.get("project") or "") != nf["project"]:
            continue
        if "model" in nf and (t.get("model") or "") != nf["model"]:
            continue
        if "kind" in nf and (t.get("kind") or "") != nf["kind"]:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(t.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        if allowed_task_ids is not None and t.get("id") not in allowed_task_ids:
            continue
        tasks.append(t)

    filtered_task_ids = {t.get("id") for t in tasks}
    has_task_scope_filter = any(k in nf for k in ("project", "model", "kind", "strategy", "experiment"))

    attempts = []
    for a in all_attempts:
        tid = a.get("task_id")
        parent_task = all_tasks_by_id.get(tid) if tid is not None else None
        if "strategy" in nf and (a.get("strategy") or "") != nf["strategy"]:
            continue
        if "model" in nf and (a.get("model") or "") != nf["model"]:
            continue
        if "project" in nf:
            if not parent_task or (parent_task.get("project") or "") != nf["project"]:
                continue
        if "kind" in nf:
            if not parent_task or (parent_task.get("kind") or "") != nf["kind"]:
                continue
        if "experiment" in nf and tid not in filtered_task_ids:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(a.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        attempts.append(a)

    tel_records = []
    for r in all_tel:
        if "project" in nf and (r.get("project") or "") != nf["project"]:
            continue
        if "model" in nf and (r.get("model") or "") != nf["model"]:
            continue
        if "kind" in nf and (r.get("kind") or "") != nf["kind"]:
            continue
        if "strategy" in nf and (r.get("strategy") or "") != nf["strategy"]:
            continue
        if "experiment" in nf and (r.get("experiment") or "") != nf["experiment"]:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(r.get("ts"))
            if ts is None or ts < cutoff_dt:
                continue
        tel_records.append(r)

    escalations = []
    for e in all_escalations:
        if "project" in nf and (e.get("project") or "") != nf["project"]:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(e.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        if has_task_scope_filter and any(k in nf for k in ("model", "kind", "strategy", "experiment")):
            etids = set(_parse_json_list(e.get("task_ids")))
            if not (etids & filtered_task_ids):
                continue
        escalations.append(e)

    plans = []
    for p in all_plans:
        if "project" in nf and (p.get("project") or "") != nf["project"]:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(p.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        plans.append(p)

    plan_reqs = []
    for pr in all_plan_reqs:
        if "project" in nf and (pr.get("project") or "") != nf["project"]:
            continue
        if cutoff_dt is not None:
            ts = _parse_ts(pr.get("created"))
            if ts is None or ts < cutoff_dt:
                continue
        plan_reqs.append(pr)

    events = []
    for ev in all_events:
        if cutoff_dt is not None:
            ts = _parse_ts(ev.get("ts"))
            if ts is None or ts < cutoff_dt:
                continue
        if has_task_scope_filter:
            tid = ev.get("task_id")
            if tid is not None and tid not in filtered_task_ids:
                continue
        events.append(ev)

    artifacts = []
    for art in all_artifacts:
        if "project" in nf and (art.get("project") or "") != nf["project"]:
            continue
        if "model" in nf and (art.get("model") or "") != nf["model"]:
            continue
        if "kind" in nf and (art.get("kind") or "") != nf["kind"]:
            continue
        artifacts.append(art)

    usage_period = []
    for u in all_usage:
        if cutoff_day is not None and (u.get("day") or "") < cutoff_day:
            continue
        usage_period.append(u)

    experiments = list_experiments(
        db,
        limit=20,
        name=nf.get("experiment"),
        cutoff_dt=cutoff_dt,
    )

    return {
        "filters": nf,
        "cutoff_dt": cutoff_dt,
        "exists": exists,
        "provider_meta": provider_meta,
        "all_tasks_by_id": all_tasks_by_id,
        "tasks": tasks,
        "all_attempts": all_attempts,
        "attempts": attempts,
        "tel_records": tel_records,
        "escalations": escalations,
        "plans": plans,
        "plan_reqs": plan_reqs,
        "events": events,
        "all_usage": all_usage,
        "usage_period": usage_period,
        "artifacts": artifacts,
        "experiments": experiments,
    }


def compute_analytics(db, filters=None, context_windows=None):
    """Aggregate real Synapse analytics across all 8 domains + experiments + advisor.

    Parameters
    ----------
    db : sqlite3.Connection
        SQLite connection (works with or without sqlite3.Row row_factory).
    filters : dict | None
        Optional filter dict supporting: project, days, model, kind, strategy, experiment.
    context_windows : dict | None
        Optional mapping of worker_id (or model name) -> known context window int
        (e.g. from live model discovery). Never fabricated if absent.
    """
    ds = _load_filtered_dataset(db, filters=filters)
    return _compute_analytics_from_dataset(ds, context_windows=context_windows)


def _compute_analytics_from_dataset(ds, context_windows=None):
    nf = ds["filters"]
    exists = ds["exists"]
    provider_meta = ds["provider_meta"]
    all_tasks_by_id = ds["all_tasks_by_id"]
    tasks = ds["tasks"]
    attempts = ds["attempts"]
    tel_records = ds["tel_records"]
    escalations = ds["escalations"]
    plans = ds["plans"]
    plan_reqs = ds["plan_reqs"]
    events = ds["events"]
    all_usage = ds["all_usage"]
    usage_period = ds["usage_period"]
    artifacts = ds["artifacts"]
    experiments = ds["experiments"]

    ctx_map = dict(context_windows or {})

    def worker_context_window(worker_id, model_name):
        if worker_id in ctx_map and int(ctx_map[worker_id] or 0) > 0:
            return int(ctx_map[worker_id])
        if model_name in ctx_map and int(ctx_map[model_name] or 0) > 0:
            return int(ctx_map[model_name])
        meta = provider_meta.get(worker_id)
        if meta and int(meta.get("context_limit") or 0) > 0:
            return int(meta["context_limit"])
        return None

    # Count total recorded attempts per task_id across all_attempts (for accurate first-pass detection)
    attempts_per_task = Counter()
    for a in ds["all_attempts"]:
        tid = a.get("task_id")
        if tid is not None:
            attempts_per_task[tid] += 1

    # Also inspect telemetry_records attempt_no per task if attempts table not present
    tel_max_attempt = {}
    for r in tel_records:
        tid = r.get("task_id")
        ano = r.get("attempt_no")
        if tid is not None and ano is not None:
            tel_max_attempt[tid] = max(tel_max_attempt.get(tid, 0), int(ano))

    def is_first_pass_eligible_root(t):
        return t.get("parent") is None and t.get("status") in ("passed", "failed")

    def passed_on_first_try(t):
        if t.get("status") != "passed":
            return False
        tid = t.get("id")
        if attempts_per_task.get(tid, 0) > 1:
            return False
        if tel_max_attempt.get(tid, 0) > 1:
            return False
        return True

    # ---- Domain 1: Overview ----
    status_counts = Counter((t.get("status") or "unknown") for t in tasks)
    total_tasks = len(tasks)
    passed = status_counts["passed"]
    failed = status_counts["failed"]
    review = status_counts["review"]
    queued = status_counts["queued"]
    running = status_counts["running"]
    paused = status_counts["paused"]
    escalated_status = status_counts["escalated"]
    cancelled = status_counts["cancelled"]
    decided = passed + failed
    lab_tasks = sum(1 for t in tasks if bool(t.get("lab")))

    fp_roots = [t for t in tasks if is_first_pass_eligible_root(t)]
    fp_decided = len(fp_roots)
    fp_passed = sum(1 for t in fp_roots if passed_on_first_try(t))

    local_passed = 0
    total_local_runtime_ms = 0
    local_runtime_n = 0
    remote_worker_calls = 0
    remote_task_ids_counted = set()

    for t in tasks:
        wid = t.get("worker") or "local"
        rev = t.get("revision") or ""
        local = _is_local_worker(wid, rev, provider_meta)
        ch = bool(t.get("cache_hit"))
        ms = max(0, int(t.get("ms") or 0))
        tok = max(0, int(t.get("tokens") or 0))
        st = t.get("status") or ""
        if st == "passed" and local:
            local_passed += 1
        if local and not ch and ms > 0:
            total_local_runtime_ms += ms
            local_runtime_n += 1
        if not local and not ch and (st in ("passed", "failed", "review") or ms > 0 or tok > 0):
            remote_worker_calls += 1
            if t.get("id") is not None:
                remote_task_ids_counted.add(t["id"])

    open_escalations = sum(1 for e in escalations if (e.get("status") or "open") == "open")
    resolved_escalations = sum(1 for e in escalations if (e.get("status") or "") != "open")
    escalation_total = len(escalations) if exists["escalations"] else 0

    tel_high_end_extra = 0
    for r in tel_records:
        if r.get("high_end_ai") == 1:
            tid = r.get("task_id")
            if tid is None or tid not in remote_task_ids_counted:
                tel_high_end_extra += 1

    high_end_total = remote_worker_calls + escalation_total + tel_high_end_extra

    overview = {
        "n": total_tasks,
        "total_tasks": total_tasks,
        "lab_tasks": lab_tasks,
        "engineering_tasks": total_tasks - lab_tasks,
        "passed": passed,
        "failed": failed,
        "review": review,
        "queued": queued,
        "running": running,
        "paused": paused,
        "escalated": escalated_status,
        "escalated_paused": paused + escalated_status,
        "cancelled": cancelled,
        "decided": decided,
        "first_pass_rate": round(fp_passed / fp_decided, 4) if fp_decided > 0 else None,
        "first_pass_passed": fp_passed,
        "first_pass_n": fp_decided,
        "final_pass_rate": round(passed / decided, 4) if decided > 0 else None,
        "final_pass_n": decided,
        "local_independent_rate": round(local_passed / passed, 4) if passed > 0 else None,
        "local_passed": local_passed,
        "local_independent_n": passed,
        "total_local_runtime_ms": total_local_runtime_ms,
        "local_runtime_n": local_runtime_n,
        "high_end_ai_calls": {
            "value": high_end_total,
            "n": high_end_total,
            "remote_worker_calls": remote_worker_calls,
            "escalations": escalation_total if exists["escalations"] else None,
            "open_escalations": open_escalations if exists["escalations"] else None,
            "resolved_escalations": resolved_escalations if exists["escalations"] else None,
            "telemetry_flagged_calls": tel_high_end_extra,
            "proxy_metric": True,
            "metric_type": "proxy",
            "label": "代理指标：远端 Worker 调用 + 升级工单数（不含宿主外部手工提问）",
        },
    }

    # ---- Domain 2: Models ----
    model_groups = defaultdict(list)
    for t in tasks:
        key = (t.get("model") or "unknown", t.get("revision") or "", t.get("worker") or "local")
        model_groups[key].append(t)

    # Also collect prompt/input tokens from telemetry_records keyed by (model, revision, worker, task_id)
    tel_input_by_task = {}
    for r in tel_records:
        tid = r.get("task_id")
        inp = r.get("input_tokens")
        if tid is not None and inp is not None and inp > 0:
            tel_input_by_task[tid] = inp

    model_items = []
    for (m_name, m_rev, m_worker), group in model_groups.items():
        g_passed = sum(1 for t in group if t.get("status") == "passed")
        g_failed = sum(1 for t in group if t.get("status") == "failed")
        g_review = sum(1 for t in group if t.get("status") == "review")
        g_decided = g_passed + g_failed

        g_fp_roots = [t for t in group if is_first_pass_eligible_root(t)]
        g_fp_n = len(g_fp_roots)
        g_fp_passed = sum(1 for t in g_fp_roots if passed_on_first_try(t))

        lat_samples = []
        tot_tokens = 0
        tps_tokens = 0
        tps_ms = 0
        tps_n = 0
        ctx_win = worker_context_window(m_worker, m_name)
        ctx_ratios = []
        measured_n = 0

        for t in group:
            if bool(t.get("cache_hit")):
                continue
            ms = int(t.get("ms") or 0)
            tok = int(t.get("tokens") or 0)
            st = t.get("status") or ""
            if st in ("passed", "failed", "review") or ms > 0 or tok > 0:
                measured_n += 1
            if tok > 0:
                tot_tokens += tok
            if ms > 0:
                lat_samples.append(ms)
            if ms > 0 and tok > 0:
                tps_tokens += tok
                tps_ms += ms
                tps_n += 1
            if ctx_win:
                pt = t.get("prompt_tokens")
                if pt is None or pt <= 0:
                    pt = tel_input_by_task.get(t.get("id"))
                if pt is not None and pt > 0:
                    ctx_ratios.append(pt / ctx_win)

        model_items.append({
            "model": m_name,
            "revision": m_rev,
            "worker": m_worker,
            "is_local": _is_local_worker(m_worker, m_rev, provider_meta),
            "n": len(group),
            "measured_n": measured_n,
            "passed": g_passed,
            "failed": g_failed,
            "review": g_review,
            "decided_n": g_decided,
            "first_pass_rate": round(g_fp_passed / g_fp_n, 4) if g_fp_n > 0 else None,
            "first_pass_n": g_fp_n,
            "final_pass_rate": round(g_passed / g_decided, 4) if g_decided > 0 else None,
            "final_pass_n": g_decided,
            "avg_ms": round(sum(lat_samples) / len(lat_samples), 1) if lat_samples else None,
            "latency_n": len(lat_samples),
            "total_tokens": tot_tokens,
            "avg_tokens_per_sec": round(tps_tokens / (tps_ms / 1000.0), 2) if tps_n > 0 and tps_ms > 0 else None,
            "throughput_n": tps_n,
            "context_window": ctx_win,
            "avg_context_utilization": round(sum(ctx_ratios) / len(ctx_ratios), 4) if ctx_ratios else None,
            "context_utilization_n": len(ctx_ratios),
        })

    model_items.sort(key=lambda x: (-x["n"], x["model"], x["worker"]))
    models_domain = {
        "n": len(model_items),
        "total_samples": total_tasks,
        "items": model_items,
    }

    # ---- Domain 3: Granularity ----
    bucket_rows = {label: [] for label, _, _ in GRANULARITY_BUCKETS}
    for t in tasks:
        chars = len(t.get("prompt") or "") + len(t.get("context") or "")
        b_label = _granularity_bucket(chars)
        bucket_rows[b_label].append((t, chars))

    granularity_buckets = []
    for label, lo, hi in GRANULARITY_BUCKETS:
        entries = bucket_rows[label]
        b_n = len(entries)
        b_passed = sum(1 for t, _ in entries if t.get("status") == "passed")
        b_failed = sum(1 for t, _ in entries if t.get("status") == "failed")
        b_dec = b_passed + b_failed
        b_ms = [int(t.get("ms") or 0) for t, _ in entries if not bool(t.get("cache_hit")) and int(t.get("ms") or 0) > 0]

        local_entries = [
            (t, c) for t, c in entries
            if _is_local_worker(t.get("worker") or "local", t.get("revision") or "", provider_meta)
        ]
        l_passed = sum(1 for t, _ in local_entries if t.get("status") == "passed")
        l_failed = sum(1 for t, _ in local_entries if t.get("status") == "failed")
        l_dec = l_passed + l_failed
        l_ms = [int(t.get("ms") or 0) for t, _ in local_entries if not bool(t.get("cache_hit")) and int(t.get("ms") or 0) > 0]

        granularity_buckets.append({
            "bucket": label,
            "min_chars": lo,
            "max_chars": hi,
            "n": b_n,
            "passed": b_passed,
            "failed": b_failed,
            "decided_n": b_dec,
            "pass_rate": round(b_passed / b_dec, 4) if b_dec > 0 else None,
            "avg_ms": round(sum(b_ms) / len(b_ms), 1) if b_ms else None,
            "latency_n": len(b_ms),
            "local_n": len(local_entries),
            "local_passed": l_passed,
            "local_decided_n": l_dec,
            "local_pass_rate": round(l_passed / l_dec, 4) if l_dec > 0 else None,
            "local_avg_ms": round(sum(l_ms) / len(l_ms), 1) if l_ms else None,
            "local_latency_n": len(l_ms),
            "avg_chars": round(sum(c for _, c in entries) / b_n, 1) if b_n > 0 else None,
        })

    eligible_local_buckets = [b for b in granularity_buckets if b["local_decided_n"] >= 3 and b["local_pass_rate"] is not None]
    best_local_bucket = (
        max(eligible_local_buckets, key=lambda b: (b["local_pass_rate"], -(b["local_avg_ms"] or 10**9)))["bucket"]
        if eligible_local_buckets
        else None
    )
    granularity_domain = {
        "n": total_tasks,
        "buckets": granularity_buckets,
        "best_local_bucket": best_local_bucket,
    }

    # ---- Domain 4: Planning ----
    ready_buffer = 0
    blocked_tasks = 0
    pre_analyzed_ready = 0
    for t in tasks:
        if t.get("status") != "queued":
            continue
        deps = _parse_json_list(t.get("depends_on"))
        if deps and not all((all_tasks_by_id.get(dep_id) or {}).get("status") == "passed" for dep_id in deps):
            blocked_tasks += 1
        else:
            ready_buffer += 1
        if t.get("planned"):
            pre_analyzed_ready += 1

    split_info = _compute_split_depths(all_tasks_by_id, tasks)
    invalidated_count = 0
    for t in tasks:
        if t.get("status") == "paused":
            reason_txt = (t.get("reason") or "") + " " + (t.get("error") or "")
            if any(kw in reason_txt.lower() for kw in ("架构", "基线", "变更", "失效", "invalidat")):
                invalidated_count += 1

    planning_domain = {
        "n": total_tasks,
        "plans_available": exists["plans"],
        "plan_count": len(plans) if exists["plans"] else None,
        "active_plans": sum(1 for p in plans if (p.get("status") or "active") == "active") if exists["plans"] else None,
        "planned_tasks_total": sum(int(p.get("total_tasks") or 0) for p in plans) if exists["plans"] else None,
        "open_plan_requests": (
            sum(1 for pr in plan_reqs if (pr.get("status") or "open") == "open")
            if exists["plan_requests"]
            else None
        ),
        "ready_buffer": ready_buffer,
        "blocked_tasks": blocked_tasks,
        "queued_n": ready_buffer + blocked_tasks,
        "pre_analyzed_ready": pre_analyzed_ready,
        "subtask_count": split_info["subtask_count"],
        "max_split_depth": split_info["max_split_depth"],
        "avg_split_depth": split_info["avg_split_depth"],
        "paused_count": paused,
        "invalidated_count": invalidated_count,
    }

    # ---- Domain 5: Scheduling & Jev ----
    mode_groups = defaultdict(list)
    jev_used_count = 0
    jev_fallback_count = 0
    jev_latencies = []
    jev_task_ids_measured = set()
    fallback_reasons = Counter()
    cache_reorders = 0

    # Also track decision cache hits here to avoid parsing reason twice
    dec_exact_hits = 0
    dec_sim_hits = 0

    for t in tasks:
        mode = (t.get("mode") or "unknown").strip().lower()
        mode_groups[mode].append(t)
        parsed = _classify_reason(t.get("reason") or "")
        if parsed["decision_exact"]:
            dec_exact_hits += 1
        if parsed["decision_sim"]:
            dec_sim_hits += 1
        if parsed["cache_reorder"]:
            cache_reorders += 1
        if parsed["jev_used"]:
            jev_used_count += 1
            if parsed["jev_ms"] is not None:
                jev_latencies.append(parsed["jev_ms"])
                if t.get("id") is not None:
                    jev_task_ids_measured.add(t["id"])
        elif parsed["jev_fallback"]:
            jev_fallback_count += 1
            fallback_reasons[parsed["fallback_reason"] or "其他回退"] += 1
            if parsed["jev_ms"] is not None:
                jev_latencies.append(parsed["jev_ms"])
                if t.get("id") is not None:
                    jev_task_ids_measured.add(t["id"])

    # Merge telemetry_records Jev measurements for task_ids not already measured from tasks.reason
    queue_waits = []
    for r in tel_records:
        qw = r.get("queue_wait_ms")
        if qw is not None and qw >= 0:
            queue_waits.append(int(qw))
        tid = r.get("task_id")
        if tid is None or tid not in jev_task_ids_measured:
            if r.get("jev_used") == 1:
                jev_used_count += 1
                if tid is not None:
                    jev_task_ids_measured.add(tid)
            if r.get("jev_ms") is not None and int(r["jev_ms"]) >= 0:
                jev_latencies.append(int(r["jev_ms"]))
                if tid is not None:
                    jev_task_ids_measured.add(tid)

    mode_breakdown = {}
    for m_key in ("rules", "sync", "async"):
        rows_m = mode_groups.get(m_key, [])
        mp = sum(1 for t in rows_m if t.get("status") == "passed")
        mf = sum(1 for t in rows_m if t.get("status") == "failed")
        md = mp + mf
        m_ms = [int(t.get("ms") or 0) for t in rows_m if not bool(t.get("cache_hit")) and int(t.get("ms") or 0) > 0]
        mode_breakdown[m_key] = {
            "n": len(rows_m),
            "passed": mp,
            "failed": mf,
            "decided_n": md,
            "pass_rate": round(mp / md, 4) if md > 0 else None,
            "avg_ms": round(sum(m_ms) / len(m_ms), 1) if m_ms else None,
            "latency_n": len(m_ms),
        }

    jev_decision_n = jev_used_count + jev_fallback_count
    scheduling_jev = {
        "n": total_tasks,
        "modes": mode_breakdown,
        "jev_used_count": jev_used_count,
        "jev_fallback_count": jev_fallback_count,
        "jev_decision_n": jev_decision_n,
        "jev_fallback_rate": round(jev_fallback_count / jev_decision_n, 4) if jev_decision_n > 0 else None,
        "jev_avg_ms": round(sum(jev_latencies) / len(jev_latencies), 1) if jev_latencies else None,
        "jev_latency_n": len(jev_latencies),
        "fallback_reasons": dict(fallback_reasons),
        "cache_reorders": cache_reorders,
        "queue_wait_ms": {
            "avg_ms": round(sum(queue_waits) / len(queue_waits), 1) if queue_waits else None,
            "max_ms": max(queue_waits) if queue_waits else None,
            "n": len(queue_waits),
            "note": None if queue_waits else "尚无队列等待耗时采样",
        },
    }

    # ---- Domain 6: Solver ----
    attempts_avail = exists["attempts"]
    escalations_avail = exists["escalations"]
    events_avail = exists["events"]
    tel_avail = exists["telemetry_records"]

    # Determine loop guard triggers across events, attempts, and telemetry_records
    loop_guard_triggers = None
    if attempts_avail or events_avail or tel_avail:
        lg_count = 0
        lg_event_tasks = set()
        for ev in events:
            et = (ev.get("event_type") or "").lower()
            if "loop" in et:
                lg_count += 1
                if ev.get("task_id") is not None:
                    lg_event_tasks.add(ev["task_id"])
        lg_attempt_tasks = set()
        for a in attempts:
            if (a.get("status") or "").lower() == "loop_guard" or (a.get("error_type") or "").lower() == "loop_guard":
                tid = a.get("task_id")
                if tid is None or tid not in lg_event_tasks:
                    lg_count += 1
                    if tid is not None:
                        lg_attempt_tasks.add(tid)
        lg_seen_tasks = lg_event_tasks | lg_attempt_tasks
        for r in tel_records:
            if (r.get("event_type") or "").lower() == "loop_guard" or (r.get("error_type") or "").lower() == "loop_guard":
                tid = r.get("task_id")
                if tid is None or tid not in lg_seen_tasks:
                    lg_count += 1
        loop_guard_triggers = lg_count

    error_breakdown = Counter()
    by_strategy = []
    avg_attempts_per_solved = None
    solved_tasks_n = 0

    if attempts_avail:
        strat_groups = defaultdict(list)
        attempts_by_tid = defaultdict(list)
        for a in attempts:
            strat = (a.get("strategy") or "unknown").strip()
            strat_groups[strat].append(a)
            if a.get("task_id") is not None:
                attempts_by_tid[a["task_id"]].append(a)
            et = (a.get("error_type") or "").strip()
            if et:
                error_breakdown[et] += 1

        for strat, s_rows in strat_groups.items():
            s_pass = sum(1 for a in s_rows if (a.get("status") or "").lower() in ("passed", "succeeded", "ok"))
            s_fail = sum(1 for a in s_rows if (a.get("status") or "").lower() in ("failed", "error", "timeout", "loop_guard", "escalated"))
            s_dec = s_pass + s_fail
            s_ms = [int(a.get("ms") or 0) for a in s_rows if int(a.get("ms") or 0) > 0]
            s_tok = sum(max(0, int(a.get("tokens") or 0)) for a in s_rows)
            by_strategy.append({
                "strategy": strat,
                "n": len(s_rows),
                "attempts": len(s_rows),
                "succeeded": s_pass,
                "failed": s_fail,
                "decided_n": s_dec,
                "success_rate": round(s_pass / s_dec, 4) if s_dec > 0 else None,
                "avg_ms": round(sum(s_ms) / len(s_ms), 1) if s_ms else None,
                "latency_n": len(s_ms),
                "total_tokens": s_tok,
            })
        by_strategy.sort(key=lambda x: (-x["attempts"], x["strategy"]))

        solved_attempt_counts = []
        for tid, tid_rows in attempts_by_tid.items():
            t_row = all_tasks_by_id.get(tid)
            task_solved = (t_row is not None and t_row.get("status") == "passed") or any(
                (a.get("status") or "").lower() in ("passed", "succeeded", "ok") for a in tid_rows
            )
            if task_solved:
                max_no = max((int(a.get("attempt_no") or 0) for a in tid_rows), default=0)
                solved_attempt_counts.append(max(len(tid_rows), max_no))
        solved_tasks_n = len(solved_attempt_counts)
        if solved_tasks_n > 0:
            avg_attempts_per_solved = round(sum(solved_attempt_counts) / solved_tasks_n, 2)
    else:
        for r in tel_records:
            et = (r.get("error_type") or "").strip()
            if et:
                error_breakdown[et] += 1

    escalation_rate = None
    if escalations_avail:
        escalated_tids = set()
        filtered_tid_set = {t.get("id") for t in tasks}
        for e in escalations:
            for tid in _parse_json_list(e.get("task_ids")):
                if not filtered_tid_set or tid in filtered_tid_set:
                    escalated_tids.add(tid)
        for t in tasks:
            if t.get("status") == "escalated" and t.get("id") is not None:
                escalated_tids.add(t["id"])
        if total_tasks > 0:
            esc_numerator = len(escalated_tids) if escalated_tids else len(escalations)
            escalation_rate = round(min(1.0, esc_numerator / total_tasks), 4)

    solver_domain = {
        "available": attempts_avail or escalations_avail,
        "attempts_available": attempts_avail,
        "escalations_available": escalations_avail,
        "total_attempts": len(attempts) if attempts_avail else None,
        "n": len(attempts) if attempts_avail else 0,
        "by_strategy": by_strategy,
        "solved_tasks_n": solved_tasks_n,
        "avg_attempts_per_solved_task": avg_attempts_per_solved,
        "loop_guard_triggers": loop_guard_triggers,
        "escalation_count": len(escalations) if escalations_avail else None,
        "open_escalations": open_escalations if escalations_avail else None,
        "resolved_escalations": resolved_escalations if escalations_avail else None,
        "escalation_n": total_tasks if escalations_avail else 0,
        "escalation_rate": escalation_rate,
        "error_breakdown": dict(error_breakdown),
        "note": None if (attempts_avail or escalations_avail) else "当前数据库尚未初始化 V2 Solver 表（attempts/escalations）",
    }

    # ---- Domain 7: Caching (strictly separated) ----
    kv_prompt = 0
    kv_cached = 0
    kv_n = 0
    kv_positive = 0
    kv_seen_tids = set()
    for t in tasks:
        if bool(t.get("cache_hit")):
            continue
        pt = t.get("prompt_tokens")
        ct = t.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_prompt += pt
            kv_cached += ct
            kv_n += 1
            if ct > 0:
                kv_positive += 1
            if t.get("id") is not None:
                kv_seen_tids.add(t["id"])

    for r in tel_records:
        if r.get("cache_hit") == 1:
            continue
        tid = r.get("task_id")
        if tid is not None and tid in kv_seen_tids:
            continue
        pt = r.get("input_tokens")
        ct = r.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_prompt += pt
            kv_cached += ct
            kv_n += 1
            if ct > 0:
                kv_positive += 1
            if tid is not None:
                kv_seen_tids.add(tid)

    art_task_hits = sum(
        1 for t in tasks
        if bool(t.get("cache_hit")) or "工程结果缓存" in (t.get("reason") or "")
    )
    art_stored_count = len(artifacts) if exists["artifact_cache"] else None
    art_table_hits = sum(int(a.get("hits") or 0) for a in artifacts) if exists["artifact_cache"] else None

    dec_total_hits = dec_exact_hits + dec_sim_hits
    caching_domain = {
        "kv_prefix_cache": {
            "n": kv_n,
            "sample_count": kv_n,
            "prompt_tokens": kv_prompt,
            "cached_tokens": kv_cached,
            "hit_rate": round(kv_cached / kv_prompt, 4) if kv_prompt > 0 else None,
            "samples_with_hits": kv_positive,
            "metric_type": "measured",
            "note": None if kv_n > 0 else "尚无服务端 KV Prefix Cache 采样",
        },
        "decision_cache_hits": {
            "hits": dec_total_hits,
            "exact_hits": dec_exact_hits,
            "similarity_hits": dec_sim_hits,
            "n": total_tasks,
            "hit_rate": round(dec_total_hits / total_tasks, 4) if total_tasks > 0 else None,
            "metric_type": "measured",
        },
        "artifact_cache_hits": {
            "hits": art_task_hits,
            "stored_count": art_stored_count,
            "table_hits_sum": art_table_hits,
            "n": total_tasks,
            "hit_rate": round(art_task_hits / total_tasks, 4) if total_tasks > 0 else None,
            "metric_type": "measured",
        },
    }

    # ---- Domain 8: Cost & Budget ----
    local_tokens = 0
    remote_tokens = 0
    local_tasks_n = 0
    remote_tasks_n = 0
    for t in tasks:
        if bool(t.get("cache_hit")):
            continue
        tok = max(0, int(t.get("tokens") or 0))
        if _is_local_worker(t.get("worker") or "local", t.get("revision") or "", provider_meta):
            local_tokens += tok
            local_tasks_n += 1
        else:
            remote_tokens += tok
            remote_tasks_n += 1
    total_tokens_all = local_tokens + remote_tokens

    today = today_utc()
    today_usage = []
    for u in all_usage:
        if u.get("day") != today:
            continue
        wid = u.get("worker") or "local"
        tok = max(0, int(u.get("tokens") or 0))
        calls = max(0, int(u.get("calls") or 0))
        budget = int((provider_meta.get(wid) or {}).get("daily_budget") or 0)
        today_usage.append({
            "worker": wid,
            "is_local": _is_local_worker(wid, "", provider_meta),
            "tokens": tok,
            "calls": calls,
            "daily_budget": budget,
            "budget_utilization": round(tok / budget, 4) if budget > 0 else None,
        })
    today_usage.sort(key=lambda x: (-x["tokens"], x["worker"]))

    period_usage_by_worker = defaultdict(lambda: {"tokens": 0, "calls": 0})
    for u in usage_period:
        wid = u.get("worker") or "local"
        period_usage_by_worker[wid]["tokens"] += max(0, int(u.get("tokens") or 0))
        period_usage_by_worker[wid]["calls"] += max(0, int(u.get("calls") or 0))

    cost_and_budget = {
        "n": local_tasks_n + remote_tasks_n,
        "local_tokens": local_tokens,
        "remote_tokens": remote_tokens,
        "total_tokens": total_tokens_all,
        "local_token_share": round(local_tokens / total_tokens_all, 4) if total_tokens_all > 0 else None,
        "local_tasks_n": local_tasks_n,
        "remote_tasks_n": remote_tasks_n,
        "today_utc": today,
        "worker_usage_available": exists["worker_usage"],
        "today_worker_usage": today_usage,
        "period_worker_usage": [
            {
                "worker": wid,
                "is_local": _is_local_worker(wid, "", provider_meta),
                "tokens": vals["tokens"],
                "calls": vals["calls"],
            }
            for wid, vals in sorted(period_usage_by_worker.items(), key=lambda kv: (-kv[1]["tokens"], kv[0]))
        ],
        "api_cost_usd": None,
        "api_cost_note": "未配置单价，不估算",
        "power_kwh": None,
        "power_kwh_note": "本机未接入功耗传感器",
        "unavailable_metrics": {
            "api_cost_usd": "未配置单价，不估算",
            "power_kwh": "本机未接入功耗传感器",
        },
    }

    result = {
        "generated_at": now(),
        "filters": nf,
        "data_sources": {k: v for k, v in exists.items() if k != "configuration"},
        "definitions": METRIC_DEFINITIONS,
        "overview": overview,
        "models": models_domain,
        "granularity": granularity_domain,
        "planning": planning_domain,
        "scheduling_jev": scheduling_jev,
        "solver": solver_domain,
        "caching": caching_domain,
        "cost_and_budget": cost_and_budget,
        "experiments": experiments,
    }
    result["recommendations"] = generate_recommendations(result)
    return result


def _sanitize_task_export(t):
    """Return a privacy-safe task metadata dict (never includes raw prompt/output/context)."""
    prompt = t.get("prompt") or ""
    context = t.get("context") or ""
    output = t.get("output") or ""
    return {
        "id": t.get("id"),
        "parent_id": t.get("parent"),
        "project": redact_text(t.get("project") or "", max_len=120),
        "title": redact_text(t.get("title") or "", max_len=120),
        "kind": t.get("kind") or "",
        "effort": t.get("effort") or "",
        "selected": t.get("selected") or "",
        "mode": t.get("mode") or "",
        "worker": t.get("worker") or "local",
        "model": redact_text(t.get("model") or "", max_len=160),
        "revision": t.get("revision") or "",
        "status": t.get("status") or "",
        "lab": bool(t.get("lab")),
        "scored": bool(t.get("scored")),
        "cache_hit": bool(t.get("cache_hit")),
        "ms": int(t.get("ms") or 0),
        "tokens": int(t.get("tokens") or 0),
        "prompt_tokens": t.get("prompt_tokens"),
        "cached_tokens": t.get("cached_tokens"),
        "prompt_chars": len(prompt),
        "context_chars": len(context),
        "output_chars": len(output),
        "reason": redact_text(t.get("reason") or "", max_len=160),
        "error": redact_text(t.get("error") or "", max_len=120),
        "created": t.get("created") or "",
        "updated": t.get("updated") or "",
    }


def _sanitize_attempt_export(a):
    return {
        "id": a.get("id"),
        "task_id": a.get("task_id"),
        "attempt_no": a.get("attempt_no"),
        "strategy": redact_text(a.get("strategy") or "", max_len=64),
        "worker": redact_text(a.get("worker") or "", max_len=64),
        "model": redact_text(a.get("model") or "", max_len=160),
        "revision": redact_text(a.get("revision") or "", max_len=64),
        "error_type": redact_text(a.get("error_type") or "", max_len=64),
        "checks_passed": a.get("checks_passed"),
        "checks_total": a.get("checks_total"),
        "tests_passed": a.get("tests_passed"),
        "tests_total": a.get("tests_total"),
        "ms": a.get("ms"),
        "tokens": a.get("tokens"),
        "status": redact_text(a.get("status") or "", max_len=32),
        "summary": redact_text(a.get("summary") or "", max_len=120),
        "created": a.get("created") or "",
    }


_CSV_FIELDS = (
    "record_type",
    "id",
    "task_id",
    "parent_id",
    "attempt_no",
    "created",
    "project",
    "title",
    "kind",
    "mode",
    "worker",
    "model",
    "revision",
    "strategy",
    "status",
    "ms",
    "tokens",
    "prompt_tokens",
    "cached_tokens",
    "cache_hit",
    "prompt_chars",
    "context_chars",
    "output_chars",
    "error_type",
    "reason",
)


def export_records(db, fmt="json", filters=None, context_windows=None):
    """Export sanitized analytics and records as JSON or RFC-4180 CSV (UTF-8 with BOM).

    Returns
    -------
    tuple[str, str, bytes]
        (mime_type, filename, utf8_bytes)
    """
    fmt_low = str(fmt or "json").strip().lower()
    if fmt_low not in ("json", "csv"):
        raise ValueError(f"不支持的导出格式：{fmt}，仅支持 json 或 csv")

    ds = _load_filtered_dataset(db, filters=filters)
    analytics = _compute_analytics_from_dataset(ds, context_windows=context_windows)
    safe_tasks = [_sanitize_task_export(t) for t in ds["tasks"]]
    safe_attempts = [_sanitize_attempt_export(a) for a in ds["attempts"]]
    safe_tel = [sanitize_record(r) for r in ds["tel_records"][-5000:]]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if fmt_low == "json":
        payload = {
            "exported_at": now(),
            "privacy_notice": "已脱敏导出：不包含 API Key、密钥及完整 prompt/output/context 原文",
            "analytics": analytics,
            "tasks": safe_tasks,
            "attempts": safe_attempts,
            "telemetry_records": safe_tel,
        }
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return ("application/json", f"synapse-telemetry-{stamp}.json", raw)

    # RFC-4180 CSV with UTF-8 BOM for clean Excel opening on Windows
    buf = io.StringIO()
    writer = csv.writer(buf, dialect="excel", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(_CSV_FIELDS)

    for t in safe_tasks:
        writer.writerow([
            "task",
            t["id"],
            t["id"],
            t["parent_id"] if t["parent_id"] is not None else "",
            "",
            t["created"],
            t["project"],
            t["title"],
            t["kind"],
            t["mode"],
            t["worker"],
            t["model"],
            t["revision"],
            "",
            t["status"],
            t["ms"],
            t["tokens"],
            t["prompt_tokens"] if t["prompt_tokens"] is not None else "",
            t["cached_tokens"] if t["cached_tokens"] is not None else "",
            1 if t["cache_hit"] else 0,
            t["prompt_chars"],
            t["context_chars"],
            t["output_chars"],
            t["error"],
            t["reason"],
        ])

    for a in safe_attempts:
        writer.writerow([
            "attempt",
            a["id"],
            a["task_id"] if a["task_id"] is not None else "",
            "",
            a["attempt_no"] if a["attempt_no"] is not None else "",
            a["created"],
            "",
            a["summary"],
            "",
            "",
            a["worker"],
            a["model"],
            a["revision"],
            a["strategy"],
            a["status"],
            a["ms"] if a["ms"] is not None else "",
            a["tokens"] if a["tokens"] is not None else "",
            "",
            "",
            "",
            "",
            "",
            "",
            a["error_type"],
            "",
        ])

    # If no tasks/attempts exist yet, include telemetry_records rows so CSV still exports recorded telemetry
    if not safe_tasks and not safe_attempts:
        for idx, r in enumerate(safe_tel, start=1):
            writer.writerow([
                "telemetry",
                idx,
                r["task_id"] if r["task_id"] is not None else "",
                r["parent_id"] if r["parent_id"] is not None else "",
                r["attempt_no"] if r["attempt_no"] is not None else "",
                r["ts"] or "",
                r["project"] or "",
                r["event_type"] or "",
                r["kind"] or "",
                r["strategy_mode"] or "",
                r["worker"] or "",
                r["model"] or "",
                r["revision"] or "",
                r["strategy"] or "",
                r["status"] or "",
                r["duration_ms"] if r["duration_ms"] is not None else "",
                (r["input_tokens"] or 0) + (r["output_tokens"] or 0)
                if (r["input_tokens"] is not None or r["output_tokens"] is not None)
                else "",
                r["input_tokens"] if r["input_tokens"] is not None else "",
                r["cached_tokens"] if r["cached_tokens"] is not None else "",
                r["cache_hit"] if r["cache_hit"] is not None else "",
                "",
                "",
                "",
                r["error_type"] or "",
                r["experiment"] or "",
            ])

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return ("text/csv", f"synapse-telemetry-{stamp}.csv", csv_bytes)
