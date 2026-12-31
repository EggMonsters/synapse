"""Durable local queue, quality gates and empirical profiles."""

import ipaddress
import json
import math
import re
import sqlite3
import threading
import time
import traceback
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import cache_manager
import context_assembler
import lab
import models
import perf_monitor
import planner
import project_memory
import providers
import quality_gates
import solver
import telemetry
from scheduler import Scheduler

_RECALLED_RE = re.compile(r"^- \[#(\d+)\]", re.MULTILINE)
_TASK_COLUMNS = (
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


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def today_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _clean_path_list(raw, name, limit=40):
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                raw = parsed
            else:
                raw = [s.strip() for s in raw.splitlines() if s.strip()]
        except ValueError:
            raw = [s.strip() for s in raw.splitlines() if s.strip()]
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError(f"{name} 必须是最多 {limit} 项的路径列表")
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str) or len(item) > 300:
            raise ValueError(f"{name} 包含无效路径")
        norm = item.strip().replace("\\", "/")
        if norm.startswith("./"):
            norm = norm[2:]
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _clean_dep_list(raw, limit=30):
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError("depends_on 必须是整数任务编号列表") from exc
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError(f"depends_on 必须是最多 {limit} 项的整数列表")
    out = []
    seen = set()
    for item in raw:
        if type(item) is not int or item <= 0:
            raise ValueError("depends_on 中的任务编号必须是正整数")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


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


def is_loopback(url):
    host = (urlsplit(url).hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def field(data, name, limit, default=""):
    value = data.get(name, default)
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name} 必须是长度不超过 {limit} 的文本")
    return value.strip()


def get_task(db, task_id):
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise KeyError("任务不存在")
    return as_task(row)


def as_task(row, include_context=True):
    item = dict(row, lab=bool(row["lab"]))
    if "no_cache" in item:
        item["no_cache"] = bool(item["no_cache"])
    if "cache_hit" in item:
        item["cache_hit"] = bool(item["cache_hit"])
    item["read_files"] = _parse_json_list(item.get("read_files"))
    item["write_files"] = _parse_json_list(item.get("write_files"))
    item["depends_on"] = _parse_json_list(item.get("depends_on"))
    item["fencing_token"] = int(item.get("fencing_token") or 0)
    item["strategy"] = item.get("strategy") or "direct"
    item["attempt_no"] = int(item.get("attempt_no") or 1)
    item["arch_version"] = item.get("arch_version") or "v1"
    raw_temp = item.get("temperature")
    item["temperature"] = float(raw_temp) if raw_temp is not None else None
    ctx = item.get("context") or ""
    item["context_chars"] = len(ctx)
    item["context_files"] = list(cache_manager.extract_files(ctx))
    if not include_context:
        item["context"] = ""
    return item


def _append_reason(existing, addition):
    cur = (existing or "").strip()
    add = (addition or "").strip()
    if not add:
        return cur
    if add in cur:
        return cur
    return f"{cur} · {add}" if cur else add


def _solver_chain_root_id(db, task):
    """Walk parent chain while task is a retry/solve continuation (attempt_no > 1)."""
    cur = task
    seen = {int(cur["id"])}
    while int(cur.get("attempt_no") or 1) > 1 and cur.get("parent"):
        pid = int(cur["parent"])
        if pid in seen:
            break
        seen.add(pid)
        row = db.execute("SELECT id, parent, attempt_no FROM tasks WHERE id=?", (pid,)).fetchone()
        if row is None:
            break
        cur = dict(row)
    return int(cur["id"])


def _split_depth(db, task):
    """Count decomposition hops along parent chain (ignoring attempt_no > 1 retries)."""
    depth = 0
    cur = task
    seen = {int(cur["id"])} if cur.get("id") is not None else set()
    while cur.get("parent"):
        pid = int(cur["parent"])
        if pid in seen:
            break
        seen.add(pid)
        is_retry = int(cur.get("attempt_no") or 1) > 1
        row = db.execute("SELECT id, parent, attempt_no FROM tasks WHERE id=?", (pid,)).fetchone()
        if row is None:
            break
        if not is_retry:
            depth += 1
        cur = dict(row)
    return depth


def _downstream_dependents(db, seed_ids):
    """Return sorted IDs of active/blocked tasks that transitively depend on `seed_ids`."""
    seeds = {int(i) for i in seed_ids if i is not None}
    if not seeds:
        return []
    rows = db.execute(
        "SELECT id, depends_on FROM tasks WHERE status NOT IN ('passed', 'cancelled')"
    ).fetchall()
    dependents = defaultdict(list)
    for row in rows:
        tid = int(row["id"])
        for dep in _parse_json_list(row["depends_on"]):
            try:
                dep_id = int(dep)
            except (TypeError, ValueError):
                continue
            dependents[dep_id].append(tid)
    visited = set(seeds)
    found = set()
    q = deque(sorted(seeds))
    while q:
        cur = q.popleft()
        for child in dependents.get(cur, ()):
            if child not in visited:
                visited.add(child)
                found.add(child)
                q.append(child)
    return sorted(found)


def profiles(db):
    # Transport failures, artifact cache replays and tasks awaiting inspection are not model samples.
    rows = db.execute("""
        SELECT model,revision,kind,selected AS effort,count(*) AS total,
               sum(status='passed') AS passed, round(avg(ms)) AS avg_ms,
               sum(tokens) AS tokens,sum(lab) AS lab_count
        FROM tasks WHERE scored=1 AND COALESCE(cache_hit,0)=0
        GROUP BY model,revision,kind,selected ORDER BY model,revision,kind,avg_ms
    """)
    return [dict(row) for row in rows]


def insert(db, data, benchmark=False):
    config = providers.load(db)
    items = providers.available(config)
    preferred_worker = field(data, "preferred_worker", 64, "")
    if not preferred_worker and isinstance(data.get("worker"), str) and data.get("worker") in items and items[data["worker"]]["protocol"] == "chat" and data.get("pin_worker"):
        preferred_worker = data["worker"]
    if preferred_worker:
        if preferred_worker not in items or items[preferred_worker]["protocol"] != "chat":
            raise ValueError(f"指定的执行模型不可用：{preferred_worker}")
    worker_id = preferred_worker or config["worker"]
    judge_id = config["judge"]
    worker = items[worker_id]
    prompt = field(data, "prompt", 12000)
    if not prompt:
        raise ValueError("请填写任务内容")
    kind = field(data, "kind", 16, "auto")
    effort = field(data, "effort", 16, "auto")
    allowed_efforts = (*models.EFFORTS, "auto") if worker["effort"] else (*models.EFFORTS, "auto", "default")
    if kind not in (*models.KINDS, "auto") or effort not in allowed_efforts:
        raise ValueError("无效的任务类型或推理强度")
    parent = data.get("parent")
    project = field(data, "project", 120)
    if parent is not None:
        if type(parent) is not int:
            raise ValueError("上游任务编号无效")
        prior = get_task(db, parent)
        has_failed_feedback = prior["status"] == "failed" and bool(prior["error"] or prior["evidence"])
        if prior["status"] not in ("review", "passed", "failed") or (not prior["output"] and not has_failed_feedback):
            raise ValueError("上游任务还没有可用的结果")
        project = project or prior["project"]
    read_files = _clean_path_list(data.get("read_files"), "read_files")
    write_files = _clean_path_list(data.get("write_files"), "write_files")
    depends_on = _clean_dep_list(data.get("depends_on"))
    for dep_id in depends_on:
        get_task(db, dep_id)
    target_function = field(data, "target_function", 400)
    test_command = field(data, "test_command", 500)
    title = field(data, "title", 160) or prompt.splitlines()[0][:60]
    checks = field(data, "checks", 1500)
    shared_context = cache_manager.normalize_context(field(data, "context", 36000))
    ctx_hash = cache_manager.context_hash(shared_context)
    priority = data.get("priority", 0)
    if type(priority) is not int or not -5 <= priority <= 10:
        raise ValueError("priority 必须是 -5 至 10 的整数")
    no_cache = 1 if data.get("no_cache") else 0
    strategy = field(data, "strategy", 64, "direct") or "direct"
    if strategy not in solver.STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")
    attempt_no = data.get("attempt_no", 1)
    if attempt_no is None:
        attempt_no = 1
    if type(attempt_no) is not int or not 1 <= attempt_no <= 100:
        raise ValueError("attempt_no 必须是 1 至 100 的整数")
    arch_version = field(data, "arch_version", 64, "v1") or "v1"
    raw_temp = data.get("temperature")
    if raw_temp is None or raw_temp == "":
        temperature = None
    elif isinstance(raw_temp, bool):
        raise ValueError("temperature 必须是 0 至 2 之间的数值")
    else:
        try:
            temperature = float(raw_temp)
        except (TypeError, ValueError) as exc:
            raise ValueError("temperature 必须是 0 至 2 之间的数值") from exc
        if not math.isfinite(temperature) or not 0.0 <= temperature <= 2.0:
            raise ValueError("temperature 必须是 0 至 2 之间的数值")
    task_mode = field(data, "mode", 16, "") or config["mode"]
    if task_mode not in providers.SCHEDULING_MODES:
        raise ValueError("调度模式无效，仅支持 async、sync、rules、jev_only 或 direct")
    stamp = now()
    cursor = db.execute("""
        INSERT INTO tasks (title,prompt,kind,effort,project,checks,parent,lab,created,updated,
                           model,worker,judge,mode,deadline,revision,context,context_hash,
                           priority,no_cache,read_files,write_files,target_function,
                           depends_on,test_command,preferred_worker,
                           fencing_token,strategy,attempt_no,arch_version,temperature)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)
    """, (title, prompt, kind, effort, project or "默认项目", checks, parent,
          benchmark, stamp, stamp, worker["model"], worker_id, judge_id,
          task_mode, config["timeout"], worker["revision"], shared_context,
          ctx_hash, priority, no_cache, json.dumps(read_files, ensure_ascii=False),
          json.dumps(write_files, ensure_ascii=False), target_function,
          json.dumps(depends_on), test_command, preferred_worker,
          strategy, attempt_no, arch_version, temperature))
    return get_task(db, cursor.lastrowid)


class Engine:
    def __init__(self, path, base_dir=None):
        self.path = Path(path)
        resolved = self.path.resolve()
        self.base_dir = (
            Path(base_dir).resolve()
            if base_dir is not None
            else (resolved.parent.parent if resolved.parent.name == ".synapse" else resolved.parent)
        )
        self.perf = perf_monitor.PerfMonitor()
        self.auto_split_enabled = True
        self.max_split_depth = 2
        self._state_version = 1
        self._state_cond = threading.Condition()
        self.wake = threading.Event()
        self.refresh = threading.Event()
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.monitor_thread = threading.Thread(target=self.monitor, daemon=True)
        self.scheduler = Scheduler(self)
        self.jev = False
        self.claim_lock = threading.Lock()
        self.last_affinity = None
        self.last_affinity_by_worker = {}
        self.skip_counts = {}
        self.active_by_worker = Counter()
        self.worker_failures = Counter()
        self.worker_until = {}
        self.workers_info = {}
        self.inflight_threads = set()
        self.cache_aware = True
        self.layered_prompt = True
        self.artifact_cache_enabled = True
        self.telemetry = telemetry.TelemetryCollector(self.path, auto_start=False)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            providers.init(db)
            cache_manager.init(db)
            solver.init(db)
            planner.init(db)
            telemetry.init(db)
            db.execute("""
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
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS worker_usage (
                    day TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    tokens INTEGER DEFAULT 0,
                    calls INTEGER DEFAULT 0,
                    PRIMARY KEY (day, worker)
                )
            """)
            db.execute("""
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
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            for name, spec in _TASK_COLUMNS:
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {spec}")
            db.execute("""UPDATE tasks SET status='failed',error='服务中断，可重新提交',updated=?
                          WHERE status='running'""", (now(),))
            config = providers.load(db)
            items = providers.available(config)
            worker = items[config["worker"]]
            self.info = dict(id=worker["model"], url=worker["url"], online=False,
                             context=int(worker.get("context_limit") or 0),
                             error="检测中", revision=worker["revision"], effort=worker["effort"])
            for wid, item in items.items():
                if item.get("protocol") == "chat":
                    self.workers_info[wid] = dict(
                        id=item["model"], url=item["url"], online=False,
                        context=int(item.get("context_limit") or 0), error="检测中",
                        revision=item["revision"], effort=item["effort"],
                    )

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def start(self):
        self.telemetry.start()
        self.worker.start()
        self.scheduler.worker.start()
        self.monitor_thread.start()

    def _bump_state_version(self):
        with self._state_cond:
            self._state_version += 1
            self._state_cond.notify_all()

    def wait_for_state_change(self, since_version, timeout=10.0):
        target = int(since_version)
        wait_sec = max(0.0, min(float(timeout), 10.0))
        deadline = time.monotonic() + wait_sec
        with self._state_cond:
            while self._state_version <= target and not self.stopping.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._state_cond.wait(rem)
            return self._state_version

    def stop(self, timeout=5):
        self.stopping.set()
        self.wake.set()
        self.scheduler.event.set()
        self.refresh.set()
        self._bump_state_version()
        self.join_inflight(timeout=timeout)
        for thread in (self.worker, self.scheduler.worker, self.monitor_thread):
            if isinstance(thread, threading.Thread) and thread.is_alive():
                thread.join(timeout=timeout)
        self.telemetry.stop(timeout=timeout)

    def _emit_telemetry(self, record, db=None):
        safe = telemetry.sanitize_record(record)
        emit_fn = getattr(self.telemetry, "emit", None)
        is_patched_emit = callable(emit_fn) and getattr(emit_fn, "__self__", None) is not self.telemetry
        if is_patched_emit or self.telemetry.stats()["running"]:
            self.telemetry.emit(safe)
            return
        if self.stopping.is_set():
            return
        cols = ",".join(telemetry.TELEMETRY_COLUMNS)
        placeholders = ",".join("?" for _ in telemetry.TELEMETRY_COLUMNS)
        row = tuple(safe[c] for c in telemetry.TELEMETRY_COLUMNS)
        if db is not None:
            db.execute(f"INSERT INTO telemetry_records ({cols}) VALUES ({placeholders})", row)
        else:
            with self.connect(True) as conn:
                conn.execute(f"INSERT INTO telemetry_records ({cols}) VALUES ({placeholders})", row)

    def notify_providers_changed(self):
        with self.connect() as db:
            config = providers.load(db)
        items = providers.available(config)
        worker = items[config["worker"]]
        if (self.info.get("revision") != worker["revision"]
                or self.info.get("id") != worker["model"]
                or self.info.get("url") != worker["url"]):
            self.info = dict(id=worker["model"], url=worker["url"], online=False,
                             context=int(worker.get("context_limit") or 0),
                             error="检测中", revision=worker["revision"], effort=worker["effort"])
        for wid, item in items.items():
            if item.get("protocol") != "chat":
                continue
            prev = self.workers_info.get(wid) or {}
            if prev.get("revision") != item["revision"] or prev.get("url") != item["url"] or prev.get("id") != item["model"]:
                self.workers_info[wid] = dict(
                    id=item["model"], url=item["url"], online=False,
                    context=int(item.get("context_limit") or 0), error="检测中",
                    revision=item["revision"], effort=item["effort"],
                )
        for stale in list(self.workers_info):
            if stale not in items:
                self.workers_info.pop(stale, None)
        if config["mode"] == "rules":
            self.jev = False
        self._bump_state_version()
        self.refresh.set()
        self.wake.set()
        self.scheduler.event.set()

    def monitor(self):
        while not self.stopping.is_set():
            self.refresh.clear()
            try:
                with self.connect() as db:
                    config = providers.load(db)
                items = providers.available(config)
                worker = providers.resolve(config, config["worker"])
            except Exception as exc:
                self.info = dict(id="", url="", online=False, context=0, error=str(exc),
                                 revision="", effort=False)
                self.jev = False
            else:
                try:
                    self.info = models.discover(worker)
                except Exception as exc:
                    self.info = dict(id=worker["model"], url=worker["url"], online=False,
                                     context=int(worker.get("context_limit") or 0), error=str(exc),
                                     revision=worker["revision"], effort=worker["effort"])
                self.workers_info[config["worker"]] = dict(self.info)
                if config.get("pool_mode") == "pool":
                    for wid, item in items.items():
                        if wid == config["worker"] or item.get("protocol") != "chat" or not item.get("enabled", True):
                            continue
                        try:
                            resolved = providers.resolve(config, wid)
                            self.workers_info[wid] = models.discover(resolved)
                        except Exception as exc:
                            self.workers_info[wid] = dict(
                                id=item["model"], url=item["url"], online=False,
                                context=int(item.get("context_limit") or 0), error=str(exc),
                                revision=item["revision"], effort=item["effort"],
                            )
                if config["mode"] == "rules":
                    self.jev = False
                else:
                    try:
                        judge = providers.resolve(config, config["judge"])
                        self.jev = bool(models.judge_online(judge))
                    except Exception:
                        self.jev = False
            if not self.stopping.is_set():
                self.refresh.wait(12)

    def _today_usage_map(self, db):
        rows = db.execute("SELECT worker,tokens,calls FROM worker_usage WHERE day=?", (today_utc(),)).fetchall()
        return {r["worker"]: {"tokens": int(r["tokens"] or 0), "calls": int(r["calls"] or 0)} for r in rows}

    def _record_usage(self, db, worker_id, tokens):
        db.execute("""
            INSERT INTO worker_usage (day, worker, tokens, calls) VALUES (?, ?, ?, 1)
            ON CONFLICT(day, worker) DO UPDATE SET tokens=tokens+excluded.tokens, calls=calls+1
        """, (today_utc(), worker_id, max(0, int(tokens or 0))))

    def workers_snapshot(self, db, config):
        items = providers.available(config)
        usage = self._today_usage_map(db)
        now_t = time.monotonic()
        result = []
        with self.claim_lock:
            active_copy = dict(self.active_by_worker)
            until_copy = dict(self.worker_until)
        for wid, item in items.items():
            if item.get("protocol") != "chat":
                continue
            info = self.workers_info.get(wid) or (self.info if wid == config["worker"] else {})
            cooldown = max(0, math.ceil(until_copy.get(wid, 0) - now_t))
            u = usage.get(wid) or {"tokens": 0, "calls": 0}
            result.append({
                "id": wid,
                "name": item["name"],
                "model": item["model"] or info.get("id", ""),
                "url": item["url"],
                "is_local": is_loopback(item["url"]),
                "builtin": bool(item.get("builtin", False)),
                "effort": bool(item.get("effort", False)),
                "enabled": bool(item.get("enabled", True)),
                "online": bool(info.get("online", False)),
                "context": int(info.get("context") or item.get("context_limit") or 0),
                "error": info.get("error", ""),
                "concurrency": int(item.get("concurrency") or 1),
                "active": int(active_copy.get(wid, 0)),
                "timeout": int(item.get("timeout") or 420),
                "daily_budget": int(item.get("daily_budget") or 0),
                "daily_tokens": u["tokens"],
                "daily_calls": u["calls"],
                "cooldown": cooldown,
            })
        return result

    def state(self):
        with self.connect() as db:
            db.execute("BEGIN")
            config = providers.load(db)
            strategy_mode = config.get("strategy_mode", solver.DEFAULT_STRATEGY_MODE)
            tasks = [as_task(row, include_context=False) for row in db.execute("SELECT * FROM tasks ORDER BY id DESC")]
            solver_snap = solver.snapshot(db, strategy_mode=strategy_mode)
            return dict(
                model=self.info,
                jev=self.jev,
                tasks=tasks,
                profiles=profiles(db),
                pool_mode=config.get("pool_mode", "single"),
                workers=self.workers_snapshot(db, config),
                scheduler=self.scheduler.snapshot(db, config),
                strategy_mode=strategy_mode,
                local_only_projects=list(config.get("local_only_projects") or []),
                high_end_daily_budget=int(config.get("high_end_daily_budget") or 0),
                solver=solver_snap,
                buffer=planner.buffer_status(db),
                events=solver.recent_events(db, limit=25),
                escalations_open=solver_snap["open_escalations"],
                state_version=self._state_version,
            )

    def perf_snapshot(self, sample_hw=True):
        with self.connect() as db:
            config = providers.load(db)
            workers_live = self.workers_snapshot(db, config)
            cache_health = cache_manager.verify_artifact_cache(db, base_dir=self.base_dir)
            buf = planner.buffer_status(db)
            queue_summary = {
                "ready": buf["ready_count"],
                "blocked": buf["blocked_count"],
                "queued": buf["queued_count"],
                "running": buf["running_count"],
                "paused": buf["paused_count"],
                "escalated": buf["escalated_count"],
                "review": buf["review_count"],
                "passed": buf["passed_count"],
                "failed": buf["failed_count"],
            }
            recent_events = solver.recent_events(db, limit=15)
        return self.perf.snapshot(
            sample_hw=bool(sample_hw),
            extra={
                "workers_live": workers_live,
                "cache_health": cache_health,
                "queue_summary": queue_summary,
                "recent_events": recent_events,
            },
        )

    def _auto_split_task(self, db, task, subtasks, reason):
        """Split a task into atomic DAG subtasks, rebind downstream dependents, and pause parent."""
        parent_id = int(task["id"])
        split_res = planner.split_task_into_subtasks(db, insert, task, subtasks)
        child_ids = list(split_res["child_ids"])
        child_set = set(child_ids)

        depended_inside = set()
        for cid in child_ids:
            crow = db.execute("SELECT depends_on FROM tasks WHERE id=?", (cid,)).fetchone()
            if crow:
                for dep_id in _parse_json_list(crow["depends_on"]):
                    if dep_id in child_set:
                        depended_inside.add(dep_id)
        leaf_ids = [cid for cid in child_ids if cid not in depended_inside] or [child_ids[-1]]

        stamp = now()
        rebound_ids = []
        downstream_rows = db.execute(
            "SELECT id, depends_on FROM tasks WHERE status IN ('queued', 'paused') AND id != ?",
            (parent_id,),
        ).fetchall()
        for drow in downstream_rows:
            did = int(drow["id"])
            if did in child_set:
                continue
            deps = _parse_json_list(drow["depends_on"])
            if parent_id in deps:
                new_deps = []
                seen_d = set()
                for d in deps:
                    replacements = leaf_ids if d == parent_id else [d]
                    for r in replacements:
                        if r not in seen_d:
                            seen_d.add(r)
                            new_deps.append(r)
                db.execute(
                    "UPDATE tasks SET depends_on=?, updated=? WHERE id=?",
                    (json.dumps(new_deps), stamp, did),
                )
                rebound_ids.append(did)

        child_desc = ", ".join(f"#{cid}" for cid in child_ids)
        clean_reason = (reason or "任务自动拆分").strip()
        split_note = f"已自动拆分为子任务 {child_desc}（原因：{clean_reason}）"
        cur_row = db.execute("SELECT reason FROM tasks WHERE id=?", (parent_id,)).fetchone()
        new_reason = _append_reason((cur_row["reason"] if cur_row else task.get("reason")) or "", split_note)
        db.execute(
            "UPDATE tasks SET status='paused', reason=?, updated=? WHERE id=?",
            (new_reason, stamp, parent_id),
        )
        solver.log_event(
            db,
            "[AUTO_SPLIT]",
            f"任务 #{parent_id} 自动拆分为 {child_desc}（原因：{clean_reason[:160]}，重绑下游 {len(rebound_ids)} 项）",
            level="info",
            task_id=parent_id,
            worker=task.get("worker") or "",
        )
        return {
            **split_res,
            "leaf_ids": leaf_ids,
            "rebound_ids": rebound_ids,
            "reason": split_note,
        }

    def submit(self, data):
        with self.connect(True) as db:
            task = insert(db, data)
        self._bump_state_version()
        self.wake.set()
        self.scheduler.event.set()
        return task

    def benchmark(self, data):
        effort = field(data, "effort", 16, "low")
        ids = []
        with self.connect(True) as db:
            config = providers.load(db)
            worker = providers.available(config)[config["worker"]]
            if not worker["effort"]:
                if effort not in (*models.EFFORTS, "all", "auto", "default"):
                    raise ValueError("请选择要评估的强度")
                choices = ["auto"]
            else:
                if effort != "all" and effort not in models.EFFORTS:
                    raise ValueError("请选择要评估的强度")
                choices = models.EFFORTS if effort == "all" else [effort]
            for choice in choices:
                for kind, (title, prompt) in lab.CASES.items():
                    task = insert(db, dict(kind=kind, title=title, prompt=prompt,
                                           project="能力评估", effort=choice), True)
                    ids.append(task["id"])
        self._bump_state_version()
        self.wake.set()
        self.scheduler.event.set()
        return {"ids": ids}

    def _live_context_windows(self):
        windows = {}
        if int(self.info.get("context") or 0) > 0:
            if self.info.get("id"):
                windows[self.info["id"]] = int(self.info["context"])
            windows["local"] = int(self.info["context"])
        for wid, info in self.workers_info.items():
            ctx = int((info or {}).get("context") or 0)
            if ctx > 0:
                windows[wid] = ctx
                if info.get("id"):
                    windows[info["id"]] = ctx
        return windows

    def _enrich_escalation_unblocks(self, db, esc, seed_ids=None, persist=False):
        ids = set(seed_ids or ()) | set(esc.get("task_ids") or ())
        downstream_ids = _downstream_dependents(db, ids)
        count = len(downstream_ids)
        report = esc.get("report")
        if isinstance(report, dict):
            if persist:
                report = dict(report)
                report["unblocks_count"] = count
                report["downstream_task_ids"] = downstream_ids
                md = report.get("markdown") or ""
                line = f"- 下游阻塞任务数：{count}"
                if md and "下游阻塞任务数：" not in md:
                    md = md.replace("\n\n## 涉及文件与符号", f"\n{line}\n\n## 涉及文件与符号")
                    if "下游阻塞任务数：" not in md:
                        md = md + "\n" + line
                    report["markdown"] = md
                db.execute(
                    "UPDATE escalations SET report=?, updated=? WHERE id=?",
                    (json.dumps(report, ensure_ascii=False), now(), int(esc["id"])),
                )
                esc["report"] = report
                esc["report_markdown"] = report.get("markdown", "")
            elif esc.get("status") != "open" and "unblocks_count" in report:
                count = int(report.get("unblocks_count") or 0)
                downstream_ids = list(report.get("downstream_task_ids") or [])
        esc["unblocks_count"] = count
        esc["downstream_task_ids"] = downstream_ids
        return esc

    def import_plan(self, blueprint, supersede_previous=True, close_open_requests=True):
        with self.connect(True) as db:
            res = planner.import_blueprint(
                db,
                insert,
                blueprint,
                supersede_previous=supersede_previous,
                close_open_requests=close_open_requests,
            )
            solver.log_event(
                db,
                "[PLAN_IMPORT]",
                f"导入规划 {res['project']} {res['version']} ({res['level']})，创建 {len(res['created_ids'])} 项任务",
                level="info",
            )
        self._bump_state_version()
        self.wake.set()
        self.scheduler.event.set()
        return res

    def list_plans(self, project=None, status=None, level=None):
        with self.connect() as db:
            return planner.list_plans(db, project=project, status=status, level=level)

    def list_plan_requests(self, status="open", project=None):
        with self.connect() as db:
            return planner.list_plan_requests(db, status=status, project=project)

    def buffer_status(self, project=None, target=10, low_watermark=3):
        with self.connect() as db:
            return planner.buffer_status(db, project=project, target=target, low_watermark=low_watermark)

    def replenish_plan(self, project, target=10, low_watermark=3, reason=None):
        with self.connect(True) as db:
            status = planner.buffer_status(db, project=project, target=target, low_watermark=low_watermark)
            req = planner.ensure_planning_request(
                db, project, target=target, low_watermark=low_watermark, reason=reason
            )
            if req and req.get("created_new"):
                solver.log_event(
                    db,
                    "[PLAN_REPLENISH]",
                    f"项目 {project} 触发滚动补料请求 #{req['id']}（就绪 {status['ready_count']}/{status['target']}）",
                    level="info",
                )
        return {
            "project": project,
            "buffer": status,
            "request": req,
            "needed": bool(status["needs_replenish"]),
        }

    def list_escalations(self, status=None, project=None, limit=50):
        with self.connect() as db:
            items = solver.list_escalations(db, status=status, project=project, limit=limit)
            for item in items:
                self._enrich_escalation_unblocks(db, item, persist=False)
            open_items = [x for x in items if x.get("status") == "open"]
            other_items = [x for x in items if x.get("status") != "open"]
            open_items.sort(
                key=lambda x: (int(x.get("unblocks_count") or 0), x.get("updated") or "", int(x.get("id") or 0)),
                reverse=True,
            )
            other_items.sort(
                key=lambda x: (x.get("updated") or "", int(x.get("id") or 0)),
                reverse=True,
            )
            return open_items + other_items

    def resolve_escalation(self, esc_id, resolution, status="resolved", resume_tasks=False):
        with self.connect(True) as db:
            res = solver.resolve_escalation(db, esc_id, resolution, status=status)
            if resume_tasks and res.get("task_ids"):
                stamp = now()
                for tid in res["task_ids"]:
                    db.execute(
                        "UPDATE tasks SET status='queued', updated=? WHERE id=? AND status='escalated'",
                        (stamp, int(tid)),
                    )
            self._enrich_escalation_unblocks(db, res, persist=False)
            solver.log_event(
                db,
                "[RESOLVE]",
                f"升级工单 #{esc_id} 已处理（{res['status']}）：{str(resolution)[:160]}",
                level="info",
                task_id=(res["task_ids"][0] if res.get("task_ids") else None),
            )
        self._bump_state_version()
        if resume_tasks:
            self.wake.set()
            self.scheduler.event.set()
        return res

    def recent_events(self, limit=50, task_id=None, level=None, event_type=None):
        with self.connect() as db:
            return solver.recent_events(
                db, limit=limit, task_id=task_id, level=level, event_type=event_type
            )

    def add_adr(self, data):
        if not isinstance(data, dict):
            raise ValueError("ADR 数据必须是对象")
        project = field(data, "project", 120, "默认项目") or "默认项目"
        version = field(data, "version", 64, "v1") or "v1"
        title = field(data, "title", 200)
        decision = field(data, "decision", 4000)
        if not title or not decision:
            raise ValueError("请填写 ADR 标题与决策内容")
        rationale = field(data, "rationale", 4000, "")
        alternatives = field(data, "alternatives", 4000, "")
        revisit_when = field(data, "revisit_when", 1000, "")
        created = now()
        with self.connect(True) as db:
            cur = db.execute(
                """INSERT INTO adrs (project, version, title, decision, rationale, alternatives, revisit_when, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (project, version, title, decision, rationale, alternatives, revisit_when, created),
            )
            row = db.execute("SELECT * FROM adrs WHERE id=?", (cur.lastrowid,)).fetchone()
            solver.log_event(db, "[ADR]", f"新增架构决策 #{cur.lastrowid}（{project} {version}）：{title}", level="info")
            return dict(row)

    def list_adrs(self, project=None, limit=100):
        lim = max(1, min(int(limit or 100), 500))
        with self.connect() as db:
            if project:
                rows = db.execute(
                    "SELECT * FROM adrs WHERE project=? ORDER BY id DESC LIMIT ?",
                    (project.strip(), lim),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM adrs ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
            return [dict(r) for r in rows]

    def recover(self, prune_orphans=False, worktrees_dir=None, interrupted_action="failed"):
        wt_dir = worktrees_dir if worktrees_dir is not None else (Path(self.path).resolve().parent / "worktrees")
        with self.connect(True) as db:
            res = quality_gates.recover_workspace(
                db,
                worktrees_dir=wt_dir,
                interrupted_action=interrupted_action,
                prune_orphans=bool(prune_orphans),
            )
            solver.log_event(
                db,
                "[RECOVERY]",
                res["summary"],
                level="info" if res["ok"] else "warn",
            )
            return res

    def invalidate(self, changed_files, apply=False, project=None, reason=None):
        eff_reason = reason or quality_gates.INVALIDATION_REASON
        with self.connect(True) as db:
            res = quality_gates.analyze_invalidation(
                db,
                changed_files,
                apply=bool(apply),
                project=project,
                reason=eff_reason,
            )
            if apply and res["applied_ids"]:
                solver.log_event(
                    db,
                    "[INVALIDATE]",
                    f"架构变更影响 {len(res['applied_ids'])} 个任务（已暂停）：{res['applied_ids'][:10]}",
                    level="warn",
                )
            return res

    def analytics(self, filters=None):
        if self.telemetry.stats()["running"]:
            self.telemetry.flush(timeout=1.5)
        ctx_windows = self._live_context_windows()
        with self.connect() as db:
            return telemetry.compute_analytics(db, filters=filters, context_windows=ctx_windows)

    def export_analytics(self, fmt="json", filters=None):
        if self.telemetry.stats()["running"]:
            self.telemetry.flush(timeout=1.5)
        ctx_windows = self._live_context_windows()
        with self.connect() as db:
            return telemetry.export_records(db, fmt=fmt, filters=filters, context_windows=ctx_windows)

    def action(self, task_id, action, data):
        data = data if isinstance(data, dict) else {}
        with self.connect(True) as db:
            task = get_task(db, task_id)
            status = task["status"]
            if action == "retry" and status in ("failed", "cancelled"):
                retry_data = dict(task)
                if not task["lab"] and task["output"] and task["scored"]:
                    retry_data["parent"] = task_id
                if status == "failed":
                    retry_data["attempt_no"] = min(100, int(task.get("attempt_no") or 1) + 1)
                result = insert(db, retry_data, task["lab"])
            elif action == "cancel" and status in ("queued", "running"):
                db.execute("UPDATE tasks SET status='cancelled',updated=? WHERE id=?", (now(), task_id))
                result = get_task(db, task_id)
                solver.log_event(db, "[CANCEL]", f"任务 #{task_id} 已取消", level="info", task_id=task_id, worker=result["worker"])
            elif action == "pause" and status == "queued":
                note = field(data, "reason", 500, "")
                new_reason = _append_reason(task.get("reason") or "", note) if note else (task.get("reason") or "")
                db.execute("UPDATE tasks SET status='paused',reason=?,updated=? WHERE id=?",
                           (new_reason, now(), task_id))
                result = get_task(db, task_id)
                solver.log_event(db, "[PAUSE]", f"任务 #{task_id} 已暂停" + (f"：{note}" if note else ""),
                                 level="info", task_id=task_id, worker=result["worker"])
            elif action == "resume" and status in ("paused", "escalated"):
                note = field(data, "reason", 500, "")
                new_reason = _append_reason(task.get("reason") or "", note) if note else (task.get("reason") or "")
                db.execute("UPDATE tasks SET status='queued',reason=?,updated=? WHERE id=?",
                           (new_reason, now(), task_id))
                result = get_task(db, task_id)
                solver.log_event(db, "[RESUME]", f"任务 #{task_id} 已恢复入队" + (f"：{note}" if note else ""),
                                 level="info", task_id=task_id, worker=result["worker"])
            elif action == "solve" and status in ("failed", "review"):
                config = providers.load(db)
                strategy_mode = data.get("strategy_mode") or config.get("strategy_mode") or solver.DEFAULT_STRATEGY_MODE
                solver.mode_policy(strategy_mode)
                jev_hint = data.get("jev_hint")
                root_id = _solver_chain_root_id(db, task)
                if not solver.list_attempts(db, root_id):
                    solver.record_attempt(
                        db,
                        dict(task, id=root_id),
                        strategy=task.get("strategy") or "direct",
                        status=status,
                        error=task.get("error") or task.get("evidence") or "",
                        output=task.get("output") or "",
                        attempt_no=int(task.get("attempt_no") or 1),
                    )
                progress = solver.evaluate_progress(db, root_id)
                split_depth = _split_depth(db, task)
                can_decompose = bool(self.auto_split_enabled and split_depth < self.max_split_depth)
                step = solver.choose_next_step(
                    db,
                    dict(task, id=root_id),
                    strategy_mode=strategy_mode,
                    jev_hint=jev_hint,
                    can_decompose=can_decompose,
                    allow_temp_fallback=True,
                )
                split_handled = False
                if step["action"] == "retry":
                    next_attempt = min(100, int(task.get("attempt_no") or 1) + 1)
                    child_data = dict(task)
                    child_data["strategy"] = step["strategy"]
                    child_data["attempt_no"] = next_attempt
                    child_data["no_cache"] = True
                    child_data["temperature"] = step.get("temperature")
                    can_link_parent = bool(task["output"] or (status == "failed" and (task["error"] or task["evidence"])))
                    if can_link_parent:
                        child_data["parent"] = task_id
                    else:
                        child_data.pop("parent", None)
                    child = insert(db, child_data, task["lab"])
                    if not can_link_parent:
                        db.execute("UPDATE tasks SET parent=? WHERE id=?", (task_id, child["id"]))
                        child = get_task(db, child["id"])
                    solver.log_event(
                        db,
                        "[SOLVE]",
                        f"任务 #{task_id} 切换策略 {step['strategy']} -> #{child['id']}：{step['reason']}",
                        level="info",
                        task_id=child["id"],
                        worker=child["worker"],
                    )
                    result = {
                        **child,
                        "solver_action": "retry",
                        "progress": progress,
                        "decision": step,
                        "task": child,
                    }
                    split_handled = True
                elif step["action"] == "decompose" and can_decompose:
                    try:
                        sig_info = solver.parse_worker_signal(task.get("output") or "")
                        subtasks = solver.build_auto_subtasks(task, signal_info=sig_info, reason=step["reason"])
                        split_res = self._auto_split_task(db, task, subtasks, step["reason"])
                        updated_task = get_task(db, task_id)
                        result = {
                            **updated_task,
                            "solver_action": "decompose",
                            "child_ids": split_res["child_ids"],
                            "ref_to_id": split_res["ref_to_id"],
                            "leaf_ids": split_res["leaf_ids"],
                            "rebound_ids": split_res["rebound_ids"],
                            "progress": progress,
                            "decision": step,
                            "task": updated_task,
                        }
                        split_handled = True
                    except Exception:
                        split_handled = False
                if not split_handled:
                    downstream_ids = _downstream_dependents(db, {task_id, root_id})
                    unblocks_count = len(downstream_ids)
                    esc_reason = step["reason"]
                    if unblocks_count > 0:
                        esc_reason += f"（解除下游阻塞任务数：{unblocks_count}）"
                    new_reason = _append_reason(task.get("reason") or "", esc_reason)
                    db.execute("UPDATE tasks SET status='escalated',reason=?,updated=? WHERE id=?",
                               (new_reason, now(), task_id))
                    updated_task = get_task(db, task_id)
                    attempts = solver.list_attempts(db, root_id)
                    err_type = (
                        (attempts[-1].get("error_type") if attempts else "")
                        or solver.classify_error(task.get("error") or task.get("evidence") or "", task.get("output") or "")
                    )
                    if root_id != task_id:
                        solver.escalate_task(
                            db,
                            dict(updated_task, id=root_id),
                            reason=esc_reason,
                            error_type=err_type,
                        )
                    esc = solver.escalate_task(
                        db,
                        updated_task,
                        reason=esc_reason,
                        error_type=err_type,
                    )
                    self._enrich_escalation_unblocks(db, esc, seed_ids={task_id, root_id}, persist=True)
                    if progress.get("loop_detected"):
                        solver.log_event(
                            db,
                            "[LOOP_GUARD]",
                            f"任务 #{task_id} 触发循环保护：{progress['reason']}",
                            level="warn",
                            task_id=task_id,
                            worker=updated_task["worker"],
                        )
                    solver.log_event(
                        db,
                        "[ESCALATE]",
                        f"任务 #{task_id} 升级处理（工单 #{esc['id']}，解除下游阻塞 {unblocks_count}）：{step['reason']}",
                        level="warn",
                        task_id=task_id,
                        worker=updated_task["worker"],
                    )
                    self._emit_telemetry(
                        {
                            "event_type": "loop_guard" if progress.get("loop_detected") else "escalate",
                            "project": updated_task["project"],
                            "task_id": task_id,
                            "parent_id": updated_task.get("parent"),
                            "attempt_no": updated_task.get("attempt_no", 1),
                            "worker": updated_task["worker"],
                            "model": updated_task["model"],
                            "revision": updated_task["revision"],
                            "kind": updated_task["kind"],
                            "strategy": updated_task.get("strategy") or "direct",
                            "strategy_mode": strategy_mode,
                            "progress_detected": 1 if progress.get("progressed") else 0,
                            # Escalation is already counted via `escalations` table; keep 0 here to avoid double-counting.
                            "high_end_ai": 0,
                            "cache_hit": 0,
                            "status": "escalated",
                            "error_type": "loop_guard" if progress.get("loop_detected") else err_type,
                        },
                        db=db,
                    )
                    result = {
                        **updated_task,
                        "solver_action": step["action"],
                        "progress": progress,
                        "decision": step,
                        "escalation": esc,
                        "unblocks_count": unblocks_count,
                        "downstream_task_ids": downstream_ids,
                        "task": updated_task,
                    }
            elif action in ("approve", "reject") and status == "review":
                evidence = field(data, "evidence", 4000)
                if not evidence:
                    raise ValueError("请填写验收依据")
                target = "passed" if action == "approve" else "failed"
                db.execute("UPDATE tasks SET status=?,evidence=?,scored=1,updated=? WHERE id=?",
                           (target, evidence, now(), task_id))
                result = get_task(db, task_id)
                root_id = _solver_chain_root_id(db, result)
                att_no = int(result.get("attempt_no") or 1)
                if action == "approve":
                    if self.artifact_cache_enabled and not result.get("cache_hit"):
                        cache_manager.store_artifact(db, result, base_dir=self.base_dir)
                    db.execute(
                        """UPDATE attempts SET status='passed'
                           WHERE id = (
                               SELECT id FROM attempts WHERE task_id=? AND attempt_no=? AND status='review'
                               ORDER BY id DESC LIMIT 1
                           )""",
                        (root_id, att_no),
                    )
                    prior_err_row = db.execute(
                        """SELECT error_type FROM attempts
                           WHERE task_id=? AND COALESCE(error_type, '') != ''
                           ORDER BY attempt_no DESC, id DESC LIMIT 1""",
                        (root_id,),
                    ).fetchone()
                    prior_err = prior_err_row["error_type"] if prior_err_row else ""
                    had_prior_failure = (
                        att_no > 1
                        or result.get("parent") is not None
                        or bool(prior_err)
                    )
                    if had_prior_failure:
                        if not prior_err and result.get("parent") is not None:
                            prow = db.execute(
                                "SELECT error, evidence, output FROM tasks WHERE id=?",
                                (int(result["parent"]),),
                            ).fetchone()
                            if prow and (prow["error"] or prow["evidence"]):
                                prior_err = solver.classify_error(
                                    prow["error"] or prow["evidence"], prow["output"] or ""
                                )
                        solver.record_experience(
                            db,
                            result,
                            result.get("strategy") or "direct",
                            succeeded=True,
                            note=evidence[:300],
                            error_type=prior_err or None,
                        )
                    solver.log_event(
                        db,
                        "[PASS]",
                        f"任务 #{task_id} 验收通过：{evidence[:160]}",
                        level="info",
                        task_id=task_id,
                        worker=result["worker"],
                    )
                else:
                    cache_manager.invalidate_artifact(db, result)
                    rej_err_type = solver.classify_error(evidence, result.get("output") or "")
                    rej_err_hash = solver.hash_error(evidence, rej_err_type)
                    db.execute(
                        """UPDATE attempts SET status='failed', error_type=?, error_hash=?, summary=?
                           WHERE id = (
                               SELECT id FROM attempts WHERE task_id=? AND attempt_no=? AND status='review'
                               ORDER BY id DESC LIMIT 1
                           )""",
                        (rej_err_type, rej_err_hash, evidence[:240], root_id, att_no),
                    )
                    solver.log_event(
                        db,
                        "[REJECT]",
                        f"任务 #{task_id} 验收驳回：{evidence[:160]}",
                        level="warn",
                        task_id=task_id,
                        worker=result["worker"],
                    )
            else:
                raise ValueError("当前任务状态不支持该操作")
        self._bump_state_version()
        self.wake.set()
        self.scheduler.event.set()
        return result

    def deps_ready(self, db, task):
        deps = _parse_json_list(task.get("depends_on"))
        if not deps:
            return True
        placeholders = ",".join("?" for _ in deps)
        rows = db.execute(f"SELECT id,status FROM tasks WHERE id IN ({placeholders})", tuple(deps)).fetchall()
        by_id = {r["id"]: r["status"] for r in rows}
        return all(by_id.get(dep_id) == "passed" for dep_id in deps)

    def _files_conflict(self, task, running_writes, running_reads):
        tw = set(task.get("write_files") or ())
        tr = set(task.get("read_files") or ())
        if tw and (tw & (running_writes | running_reads)):
            return True
        if tr and (tr & running_writes):
            return True
        return False

    def _running_file_sets(self, db):
        writes, reads = set(), set()
        for row in db.execute("SELECT read_files,write_files FROM tasks WHERE status='running'").fetchall():
            writes.update(_parse_json_list(row["write_files"]))
            reads.update(_parse_json_list(row["read_files"]))
        return writes, reads

    def _worker_context_window(self, worker_id, worker_cfg):
        info = self.workers_info.get(worker_id) or (self.info if worker_id == "local" else {})
        return int(worker_cfg.get("context_limit") or info.get("context") or 0)

    def _select_worker_for_task(self, db, config, task, usage_map):
        items = providers.available(config)
        now_t = time.monotonic()
        local_only_projects = set(config.get("local_only_projects") or ())
        project_local_only = (task.get("project") or "") in local_only_projects
        high_end_budget = int(config.get("high_end_daily_budget") or 0)
        high_end_calls_today = sum(
            int((usage_map.get(k) or {}).get("calls", 0))
            for k, cfg in items.items()
            if cfg.get("protocol") == "chat" and not is_loopback(cfg.get("url") or "")
        )
        high_end_blocked = high_end_budget > 0 and high_end_calls_today >= high_end_budget

        if config.get("pool_mode", "single") != "pool":
            wid = task.get("preferred_worker") or task["worker"]
            w = items.get(wid)
            if not w or w.get("protocol") != "chat":
                return None
            w_is_local = is_loopback(w.get("url") or "")
            if project_local_only and not w_is_local:
                return None
            if high_end_blocked and not w_is_local:
                return None
            budget = int(w.get("daily_budget") or 0)
            if budget > 0 and (usage_map.get(wid, {}).get("tokens", 0) >= budget):
                return None
            return wid

        preferred = task.get("preferred_worker") or ""
        strategy_mode = config.get("strategy_mode") or solver.DEFAULT_STRATEGY_MODE
        est_tokens = context_assembler.estimate_tokens((task.get("context") or "") + "\n" + (task.get("prompt") or "")) + 200
        local_ctx_win = self._worker_context_window("local", items.get("local") or {}) if "local" in items else 0
        profs = profiles(db)
        best_wid = None
        best_score = -10**9

        for wid, w in items.items():
            if w.get("protocol") != "chat" or not w.get("url"):
                continue
            w_is_local = is_loopback(w.get("url") or "")
            if project_local_only and not w_is_local:
                continue
            if high_end_blocked and not w_is_local:
                continue
            if preferred and wid != preferred:
                continue
            if not preferred and not w.get("enabled", True):
                continue
            if self.worker_until.get(wid, 0) > now_t:
                continue
            conc = int(w.get("concurrency") or 1)
            active = int(self.active_by_worker[wid])
            if active >= conc:
                continue
            budget = int(w.get("daily_budget") or 0)
            used_today = usage_map.get(wid, {}).get("tokens", 0)
            if budget > 0 and used_today >= budget:
                continue

            score = 0.0
            ctx_win = self._worker_context_window(wid, w)
            if ctx_win > 0:
                if est_tokens + 512 <= ctx_win:
                    score += 50.0
                else:
                    score -= 100.0
            if strategy_mode == "LOCAL_FIRST":
                if w_is_local:
                    score += 80.0
            elif strategy_mode == "FAST":
                if not w_is_local or (ctx_win >= 32768 and ctx_win > local_ctx_win):
                    score += 60.0
            last_aff = self.last_affinity_by_worker.get(wid)
            if last_aff:
                score += cache_manager.affinity_score(task, last_aff) * 0.4
            if active == 0:
                score += 10.0
            # Prefer empirical reliability if samples exist for this worker's model+revision
            matching = [p for p in profs if p["model"] == w["model"] and p.get("revision") == w["revision"]]
            if matching:
                tot = sum(p["total"] for p in matching)
                pas = sum(p["passed"] for p in matching)
                score += 20.0 * ((pas + 1) / (tot + 2))
            # Mild tie-breaker favoring primary configured worker
            if wid == config["worker"]:
                score += 1.0
            if score > best_score:
                best_score = score
                best_wid = wid
        return best_wid

    def claim(self):
        reordered = False
        with self.claim_lock, self.connect(True) as db:
            if self.stopping.is_set():
                return None
            config = providers.load(db)
            items = providers.available(config)
            running_writes, running_reads = self._running_file_sets(db)
            usage_map = self._today_usage_map(db)
            raw_rows = [as_task(r) for r in db.execute("""SELECT * FROM tasks WHERE status='queued'
                                ORDER BY lab ASC, priority DESC, id ASC LIMIT 32""").fetchall()]
            ready_rows = [
                r for r in raw_rows
                if self.deps_ready(db, r) and not self._files_conflict(r, running_writes, running_reads)
            ]
            if not ready_rows:
                return None

            # Pick first ready task (with affinity preference) that has an eligible worker slot
            ordered = list(ready_rows)
            if (
                self.cache_aware
                and self.last_affinity
                and not ordered[0]["lab"]
                and ordered[0].get("mode") not in ("direct", "jev_only")
            ):
                cand, reordered = cache_manager.select_next_task(ordered, self.last_affinity, self.skip_counts)
                if cand is not None and cand["id"] != ordered[0]["id"]:
                    ordered = [cand] + [r for r in ordered if r["id"] != cand["id"]]
            chosen = None
            chosen_worker = None
            for idx, cand in enumerate(ordered):
                wid = self._select_worker_for_task(db, config, cand, usage_map)
                if wid is not None:
                    chosen = cand
                    chosen_worker = wid
                    if idx > 0:
                        reordered = False
                    break
            if chosen is None:
                return None

            self.skip_counts.pop(chosen["id"], None)
            queued_ids = {r["id"] for r in raw_rows}
            for stale_id in list(self.skip_counts):
                if stale_id not in queued_ids:
                    self.skip_counts.pop(stale_id, None)

            w_cfg = items[chosen_worker]
            snapshot = self.workers_info.get(chosen_worker, {})
            if not w_cfg["model"] and snapshot.get("online") and snapshot.get("url") == w_cfg["url"]:
                w_cfg["model"] = snapshot.get("id", "")
            cur = db.execute(
                """UPDATE tasks SET status='running', worker=?, model=?, revision=?,
                   fencing_token=COALESCE(fencing_token, 0) + 1, updated=?
                   WHERE id=? AND status='queued'""",
                (chosen_worker, w_cfg["model"], w_cfg["revision"], now(), chosen["id"]),
            )
            if not cur.rowcount:
                return None
            token_row = db.execute("SELECT fencing_token FROM tasks WHERE id=?", (chosen["id"],)).fetchone()
            chosen["fencing_token"] = int(token_row["fencing_token"] or 1)
            chosen["worker"] = chosen_worker
            chosen["model"] = w_cfg["model"]
            chosen["revision"] = w_cfg["revision"]
            self.active_by_worker[chosen_worker] += 1
            chosen["_slot_held"] = True
            if reordered:
                chosen["_reordered"] = True
            task = chosen
        if reordered:
            self.scheduler.record(cache_reorders=1)
        self._bump_state_version()
        self.scheduler.event.set()
        return task

    def _release_slot(self, worker_id):
        with self.claim_lock:
            if self.active_by_worker[worker_id] > 0:
                self.active_by_worker[worker_id] -= 1

    def _release_task_slot(self, task):
        if task.pop("_slot_held", False):
            self._release_slot(task["worker"])

    def _execute_and_release(self, task):
        wid = task["worker"]
        try:
            self.execute(task)
        except Exception as exc:
            traceback.print_exc()
            with self.claim_lock:
                self.worker_failures[wid] += 1
                if self.worker_failures[wid] >= 3:
                    self.worker_until[wid] = time.monotonic() + 60
                    self.worker_failures[wid] = 0
            with self.connect(True) as db:
                fencing_token = int(task.get("fencing_token") or 0)
                err_msg = str(exc)[:1000] or type(exc).__name__
                changed = db.execute(
                    """UPDATE tasks SET status='failed',error=?,updated=?
                       WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                    (err_msg, now(), task["id"], fencing_token),
                ).rowcount
                if changed:
                    solver.log_event(
                        db,
                        "[ERROR]",
                        f"任务 #{task['id']} 执行异常：{err_msg[:160]}",
                        level="error",
                        task_id=task["id"],
                        worker=wid,
                    )
            self._bump_state_version()
        finally:
            self._release_task_slot(task)
            self.wake.set()

    def join_inflight(self, timeout=10):
        with self.claim_lock:
            threads = list(self.inflight_threads)
        for t in threads:
            if t.is_alive():
                t.join(timeout=timeout)

    def run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                with self.connect() as db:
                    pool_mode = providers.load(db).get("pool_mode", "single")

                if pool_mode == "pool":
                    dispatched = 0
                    while not self.stopping.is_set():
                        task = self.claim()
                        if task is None:
                            break
                        dispatched += 1
                        def _runner(t_item):
                            try:
                                self._execute_and_release(t_item)
                            finally:
                                with self.claim_lock:
                                    self.inflight_threads.discard(threading.current_thread())
                        th = threading.Thread(target=_runner, args=(task,), daemon=True)
                        with self.claim_lock:
                            self.inflight_threads.add(th)
                        th.start()
                    if dispatched == 0:
                        self.wake.wait(1.0)
                    else:
                        self.wake.wait(0.2)
                else:
                    task = self.claim()
                    if task is None:
                        self.wake.wait(5)
                        continue
                    self._execute_and_release(task)
        finally:
            self.join_inflight(timeout=3)
            self.telemetry.stop(timeout=2.0)

    def execute(self, task):
        try:
            self._execute_body(task)
        finally:
            self._release_task_slot(task)

    def _generate(self, task, parent_feedback, provider):
        """Allow an isolated experiment engine to meter its own generation calls."""
        return models.generate(task, parent_feedback, provider)

    def _execute_body(self, task):
        exec_start_mono = time.perf_counter()
        queue_wait_ms = None
        created_str = task.get("created") or ""
        if created_str:
            try:
                created_dt = datetime.fromisoformat(created_str)
                queue_wait_ms = round(max(0.0, (datetime.now(timezone.utc) - created_dt).total_seconds() * 1000.0), 2)
            except ValueError:
                queue_wait_ms = None
        queue_wait_int = int(round(queue_wait_ms)) if queue_wait_ms is not None else None

        t_cls = time.perf_counter()
        task["kind"], classification = self.scheduler.classify(task)
        classify_ms = round((time.perf_counter() - t_cls) * 1000.0, 2)
        preflight_ms = None
        db_ms = 0.0

        parent_feedback = ""
        recalled = ""
        cached_artifact = None
        wid = task["worker"]
        fencing_token = int(task.get("fencing_token") or 0)
        strategy = task.get("strategy") or "direct"
        strategy_text = ""
        strategy_mode = solver.DEFAULT_STRATEGY_MODE
        provider_is_local = True
        task_mode = task.get("mode") or "async"
        is_direct = task_mode == "direct"
        is_jev_only = task_mode == "jev_only"
        bypass_py_middleware = is_direct or is_jev_only
        split_depth = 0

        # Discovery may involve network I/O. Do not hold a SQLite write lock.
        if not task["model"]:
            with self.connect() as db:
                pending = providers.resolve(providers.load(db), wid)
            if pending["url"] and not pending["model"]:
                detected = models.discover(pending)
                if not detected["online"]:
                    raise ValueError(detected["error"])
                task["model"] = detected["id"]
        t_db1 = time.perf_counter()
        with self.connect(True) as db:
            config = providers.load(db)
            strategy_mode = config.get("strategy_mode") or solver.DEFAULT_STRATEGY_MODE
            provider = providers.resolve(config, wid)
            provider_is_local = is_loopback(provider.get("url") or "")
            if not provider["model"] and task["model"]:
                provider["model"] = task["model"]
                db.execute("UPDATE tasks SET model=? WHERE id=? AND fencing_token=?",
                           (task["model"], task["id"], fencing_token))
            if provider["revision"] != task["revision"] or provider["model"] != task["model"]:
                raise ValueError("任务对应的模型配置已变更，请重新提交")
            if not provider["effort"]:
                task["selected"], reason = "default", "当前模型不区分推理强度"
            elif bypass_py_middleware:
                task["selected"] = task["effort"] if task["effort"] != "auto" else "low"
                reason = (
                    "无中间层直连（跳过 Python 路由/缓存/记忆）"
                    if is_direct
                    else "仅 Jev 决策（跳过 Python 路由/缓存/记忆）"
                )
            else:
                task["selected"], reason = models.route(task, profiles(db))
            if config.get("pool_mode") == "pool":
                reason += f" · Worker {provider['name']}"
            if task.get("_reordered"):
                reason += " · 缓存亲和调度"
            if strategy != "direct" and not is_direct:
                reason += f" · 策略 {strategy}"
                root_id = _solver_chain_root_id(db, task)
                prior_attempts = solver.list_attempts(db, root_id)
                prior_attempt = prior_attempts[-1] if prior_attempts else None
                exp_note = ""
                if prior_attempt and prior_attempt.get("error_type"):
                    exp = solver.lookup_experience(
                        db,
                        project=task.get("project") or "默认项目",
                        kind=task["kind"],
                        error_type=prior_attempt["error_type"],
                        model=task["model"],
                        revision=task["revision"],
                    )
                    if exp:
                        exp_note = exp.get("note") or ""
                strategy_text = solver.strategy_directive(
                    strategy, prior_attempt=prior_attempt, experience_note=exp_note
                )
            if task["parent"]:
                prior = get_task(db, task["parent"])
                feedback = prior["evidence"] or prior["error"]
                parent_feedback = prior["output"][:5000] + "\n验收反馈：" + feedback[:1000]
            if self.artifact_cache_enabled and not bypass_py_middleware:
                cached_artifact = cache_manager.lookup_artifact(db, task, base_dir=self.base_dir)
            if cached_artifact:
                reason += f" · 工程结果缓存 #{cached_artifact['task_id']}"
            elif not bypass_py_middleware and provider_is_local and provider.get("project_memory", False):
                recalled = project_memory.recall(db, task)
                if recalled:
                    recalled_ids = _RECALLED_RE.findall(recalled)
                    if recalled_ids:
                        reason += " · 参考 " + ",".join(f"#{i}" for i in recalled_ids)
            split_depth = _split_depth(db, task)
            changed = db.execute(
                """UPDATE tasks SET kind=?,selected=?,reason=?,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (task["kind"], task["selected"], classification + " · " + reason,
                 now(), task["id"], fencing_token),
            ).rowcount
            ctx_window = self._worker_context_window(wid, provider)
        db_ms += (time.perf_counter() - t_db1) * 1000.0
        if not changed:
            return

        # P0 Test target preflight (fast-fail BEFORE model invocation)
        test_cmd = (task.get("test_command") or "").strip()
        if not task["lab"] and test_cmd:
            t_pf = time.perf_counter()
            pf = quality_gates.preflight_test_command(self.base_dir, test_cmd)
            preflight_ms = round((time.perf_counter() - t_pf) * 1000.0, 2)
            if not pf.get("ok", True):
                pf_err = pf.get("summary") or "测试目标预检失败"
                if pf.get("suggestions"):
                    pf_err += "；" + "；".join(pf["suggestions"][:2])
                t_db_pf = time.perf_counter()
                with self.connect(True) as db:
                    pf_changed = db.execute(
                        """UPDATE tasks SET status='failed',error=?,ms=?,tokens=0,scored=0,updated=?
                           WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                        (pf_err, int(round(preflight_ms)), now(), task["id"], fencing_token),
                    ).rowcount
                    if pf_changed:
                        root_id = _solver_chain_root_id(db, task)
                        solver.record_attempt(
                            db,
                            dict(task, id=root_id),
                            strategy=strategy,
                            status="failed",
                            error=pf_err,
                            output="",
                            error_type="invalid_test_target",
                            worker=wid,
                            model=task["model"],
                            revision=task["revision"],
                            context_hash=task.get("context_hash") or "",
                            ms=int(round(preflight_ms)),
                            tokens=0,
                            summary=pf_err[:240],
                            attempt_no=int(task.get("attempt_no") or 1),
                        )
                        solver.log_event(
                            db,
                            "[PREFLIGHT_FAIL]",
                            f"任务 #{task['id']} 测试目标预检失败：{pf_err[:180]}",
                            level="warn",
                            task_id=task["id"],
                            worker=wid,
                        )
                        self._emit_telemetry(
                            {
                                "event_type": "task_execute",
                                "project": task.get("project") or "默认项目",
                                "task_id": task["id"],
                                "parent_id": task.get("parent"),
                                "attempt_no": int(task.get("attempt_no") or 1),
                                "worker": wid,
                                "model": task["model"],
                                "revision": task["revision"],
                                "kind": task["kind"],
                                "strategy": strategy,
                                "strategy_mode": strategy_mode,
                                "queue_wait_ms": queue_wait_int,
                                "duration_ms": int(round(preflight_ms)),
                                "high_end_ai": 0,
                                "cache_hit": 0,
                                "status": "failed",
                                "error_type": "invalid_test_target",
                            },
                            db=db,
                        )
                db_ms += (time.perf_counter() - t_db_pf) * 1000.0
                if pf_changed:
                    total_ms = round((time.perf_counter() - exec_start_mono) * 1000.0, 2)
                    self.perf.record_task_stage(
                        task_id=task["id"],
                        worker=wid,
                        model=task["model"],
                        status="failed",
                        cache_hit=False,
                        queue_wait_ms=queue_wait_ms,
                        classify_ms=classify_ms,
                        preflight_ms=preflight_ms,
                        db_ms=round(db_ms, 2),
                        gen_ms=0.0,
                        total_ms=total_ms,
                        tokens=0,
                        ttft_ms=None,
                    )
                    self._bump_state_version()
                return

        if cached_artifact:
            output = cached_artifact["output"]
            error = ""
            if task["checks"]:
                missing = [s.strip() for s in task["checks"].splitlines() if s.strip() not in output]
                if missing:
                    error = "缺少必需内容：" + "、".join(missing)
            status = "failed" if error else "review"
            t_db_hit = time.perf_counter()
            with self.connect(True) as db:
                changed = db.execute(
                    """UPDATE tasks SET status=?,output=?,ms=0,tokens=0,error=?,
                       scored=?,cache_hit=1,updated=?
                       WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                    (status, output, error, status != "review", now(), task["id"], fencing_token),
                ).rowcount
                if changed:
                    solver.log_event(
                        db,
                        "[CACHE_HIT]",
                        f"任务 #{task['id']} 命中工程结果缓存 #{cached_artifact['task_id']}",
                        level="info",
                        task_id=task["id"],
                        worker=wid,
                    )
                    self._emit_telemetry(
                        {
                            "event_type": "task_execute",
                            "project": task.get("project") or "默认项目",
                            "task_id": task["id"],
                            "parent_id": task.get("parent"),
                            "attempt_no": int(task.get("attempt_no") or 1),
                            "worker": wid,
                            "model": task["model"],
                            "revision": task["revision"],
                            "kind": task["kind"],
                            "strategy": strategy,
                            "strategy_mode": strategy_mode,
                            "queue_wait_ms": queue_wait_int,
                            "duration_ms": 0,
                            "high_end_ai": 0,
                            "cache_hit": 1,
                            "status": status,
                            "error_type": solver.classify_error(error, output) if error else "",
                        },
                        db=db,
                    )
            db_ms += (time.perf_counter() - t_db_hit) * 1000.0
            if changed:
                self.scheduler.record(artifact_hits=1)
                total_ms = round((time.perf_counter() - exec_start_mono) * 1000.0, 2)
                self.perf.record_task_stage(
                    task_id=task["id"],
                    worker=wid,
                    model=task["model"],
                    status=status,
                    cache_hit=True,
                    queue_wait_ms=queue_wait_ms,
                    classify_ms=classify_ms,
                    preflight_ms=preflight_ms,
                    db_ms=round(db_ms, 2),
                    gen_ms=0.0,
                    total_ms=total_ms,
                    tokens=0,
                    ttft_ms=None,
                )
                self._bump_state_version()
            return

        # P0 Output token budget estimation + proactive auto-split before generation
        pre_budget_note = ""
        if not task["lab"] and not is_direct and self.auto_split_enabled and split_depth < self.max_split_depth:
            cap = 1536 if task["lab"] else 4096
            t_bgt = time.perf_counter()
            budget = context_assembler.estimate_output_tokens(task, max_tokens=cap, base_dir=self.base_dir)
            bgt_ms = (time.perf_counter() - t_bgt) * 1000.0
            preflight_ms = round((preflight_ms or 0.0) + bgt_ms, 2)
            if budget.get("oversized"):
                subtasks = solver.build_auto_subtasks(task, reason=budget["reason"])
                split_done = False
                t_db_sp = time.perf_counter()
                with self.connect(True) as db:
                    still_mine = db.execute(
                        "SELECT 1 FROM tasks WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?",
                        (task["id"], fencing_token),
                    ).fetchone()
                    if still_mine:
                        self._auto_split_task(db, task, subtasks, budget["reason"])
                        split_done = True
                db_ms += (time.perf_counter() - t_db_sp) * 1000.0
                if split_done:
                    total_ms = round((time.perf_counter() - exec_start_mono) * 1000.0, 2)
                    self.perf.record_task_stage(
                        task_id=task["id"],
                        worker=wid,
                        model=task["model"],
                        status="paused",
                        cache_hit=False,
                        queue_wait_ms=queue_wait_ms,
                        classify_ms=classify_ms,
                        preflight_ms=preflight_ms,
                        db_ms=round(db_ms, 2),
                        gen_ms=0.0,
                        total_ms=total_ms,
                        tokens=0,
                        ttft_ms=None,
                    )
                    self._bump_state_version()
                    self.wake.set()
                    self.scheduler.event.set()
                    return
            elif budget.get("warn"):
                pre_budget_note = (
                    f"输出预算告警：{budget['estimated_output_tokens']}/{budget['max_tokens']}"
                    f"（{budget['ratio']:.0%}）"
                )

        gen_task = dict(task)
        gen_task["_memory"] = recalled
        gen_task["_layered"] = False if bypass_py_middleware else self.layered_prompt
        gen_task["_raw_direct"] = is_direct
        gen_task["_context_window"] = ctx_window
        if task.get("temperature") is not None:
            gen_task["_temperature"] = task["temperature"]
        if strategy_text:
            # Append strategy directive strictly to dynamic user prompt, preserving system prefix cache!
            gen_task["prompt"] = f"{task['prompt']}\n\n{strategy_text}"
        t_gen = time.perf_counter()
        result = self._generate(gen_task, parent_feedback, provider)
        gen_wall_ms = round((time.perf_counter() - t_gen) * 1000.0, 2)
        gen_ms = float(result.get("ms") if result.get("ms") is not None else gen_wall_ms)
        with self.claim_lock:
            self.worker_failures[wid] = 0
            if not task["lab"]:
                aff = cache_manager.task_affinity(task)
                self.last_affinity = aff
                self.last_affinity_by_worker[wid] = aff
        error = result["error"]
        output_text = result["output"]
        if not error and task["lab"]:
            error = lab.grade(task["kind"], output_text)
        if not error and task["checks"]:
            missing = [s.strip() for s in task["checks"].splitlines() if s.strip() not in output_text]
            if missing:
                error = "缺少必需内容：" + "、".join(missing)
        signal_info = solver.parse_worker_signal(output_text)
        signal_note = ""
        if signal_info["needs_decomposition"]:
            signal_note = "检测到拆分信号 NEEDS_DECOMPOSITION"
            if signal_info["reason"]:
                signal_note += f"：{signal_info['reason'][:120]}"
        elif signal_info["blocked"]:
            signal_note = "检测到阻塞信号 BLOCKED"
            if signal_info["reason"]:
                signal_note += f"：{signal_info['reason'][:120]}"
        status = "failed" if error else ("passed" if task["lab"] else "review")
        prompt_tokens = result.get("prompt_tokens")
        cached_tokens = result.get("cached_tokens")
        budget_note = result.get("budget_note") or ""
        if type(prompt_tokens) is not int or prompt_tokens <= 0:
            prompt_tokens = None
        if type(cached_tokens) is not int or not prompt_tokens or not 0 <= cached_tokens <= prompt_tokens:
            cached_tokens = None
        extra_notes = [n for n in (pre_budget_note, budget_note, signal_note) if n]
        finish_reason = str(result.get("finish_reason") or "").strip().lower()
        temp_val = task.get("temperature")
        attempt_summary = ""
        if temp_val is not None and float(temp_val) > 0:
            base_sum = error.splitlines()[0] if error else f"执行结束（状态：{status}）"
            attempt_summary = f"[temp={float(temp_val):g}] {base_sum}"[:240]

        did_post_split = False
        t_db_end = time.perf_counter()
        with self.connect(True) as db:
            if extra_notes:
                db.execute(
                    """UPDATE tasks SET reason=reason || ?
                       WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                    (" · " + " · ".join(extra_notes), task["id"], fencing_token),
                )
            changed = db.execute(
                """UPDATE tasks SET status=?,output=?,ms=?,tokens=?,error=?,scored=?,
                   prompt_tokens=?,cached_tokens=?,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (status, output_text, result["ms"], result["tokens"], error,
                 status != "review", prompt_tokens, cached_tokens, now(), task["id"], fencing_token),
            ).rowcount
            self._record_usage(db, wid, result.get("tokens") or 0)
            if changed:
                root_id = _solver_chain_root_id(db, task)
                attempt_row = solver.record_attempt(
                    db,
                    dict(task, id=root_id),
                    strategy=strategy,
                    status=status,
                    error=error,
                    output=output_text,
                    worker=wid,
                    model=task["model"],
                    revision=task["revision"],
                    context_hash=task.get("context_hash") or "",
                    ms=result["ms"],
                    tokens=result["tokens"],
                    summary=attempt_summary,
                    attempt_no=int(task.get("attempt_no") or 1),
                )
                if signal_info["needs_decomposition"]:
                    solver.log_event(
                        db,
                        "[DECOMPOSE]",
                        f"任务 #{task['id']} {signal_note}",
                        level="warn",
                        task_id=task["id"],
                        worker=wid,
                    )
                elif status == "failed":
                    solver.log_event(
                        db,
                        "[FAIL]",
                        f"任务 #{task['id']} 执行失败（{attempt_row['error_type'] or 'unknown'}）：{error[:160]}",
                        level="warn",
                        task_id=task["id"],
                        worker=wid,
                    )
                elif status == "passed":
                    solver.log_event(
                        db,
                        "[PASS]",
                        f"任务 #{task['id']} 自动验收通过（{result['ms']}ms）",
                        level="info",
                        task_id=task["id"],
                        worker=wid,
                    )
                else:
                    solver.log_event(
                        db,
                        "[REVIEW]",
                        f"任务 #{task['id']} 进入待验收（{result['ms']}ms，策略 {strategy}）",
                        level="info",
                        task_id=task["id"],
                        worker=wid,
                    )
                total_tok = int(result.get("tokens") or 0)
                out_tok = result.get("completion_tokens")
                if type(out_tok) is not int or out_tok < 0:
                    out_tok = max(0, total_tok - prompt_tokens) if (prompt_tokens is not None and total_tok > 0) else (total_tok or None)
                self._emit_telemetry(
                    {
                        "event_type": "task_execute",
                        "project": task.get("project") or "默认项目",
                        "task_id": task["id"],
                        "parent_id": task.get("parent"),
                        "attempt_no": int(task.get("attempt_no") or 1),
                        "worker": wid,
                        "model": task["model"],
                        "revision": task["revision"],
                        "kind": task["kind"],
                        "strategy": strategy,
                        "strategy_mode": strategy_mode,
                        "queue_wait_ms": queue_wait_int,
                        "duration_ms": int(result.get("ms") or 0),
                        "input_tokens": prompt_tokens,
                        "output_tokens": out_tok,
                        "cached_tokens": cached_tokens,
                        "high_end_ai": 0 if provider_is_local else 1,
                        "cache_hit": 0,
                        "status": status,
                        "error_type": attempt_row.get("error_type") or "",
                    },
                    db=db,
                )

                # P0 Post-generation auto-split on finish_reason=="length" or NEEDS_DECOMPOSITION
                if (
                    not task["lab"]
                    and self.auto_split_enabled
                    and split_depth < self.max_split_depth
                    and (finish_reason == "length" or signal_info["needs_decomposition"])
                ):
                    split_reason = (
                        "输出达到 token 上限（finish_reason=length），自动拆分子任务"
                        if finish_reason == "length"
                        else (signal_info["reason"] or "检测到 NEEDS_DECOMPOSITION 信号，自动拆分子任务")
                    )
                    subtasks = solver.build_auto_subtasks(
                        dict(task, output=output_text),
                        signal_info=signal_info,
                        reason=split_reason,
                    )
                    self._auto_split_task(db, task, subtasks, split_reason)
                    did_post_split = True
            else:
                solver.log_event(
                    db,
                    "[FENCING_BLOCKED]",
                    f"任务 #{task['id']} 过期租约（token={fencing_token}）写回被拦截",
                    level="warn",
                    task_id=task["id"],
                    worker=wid,
                )
        db_ms += (time.perf_counter() - t_db_end) * 1000.0
        if changed:
            total_ms = round((time.perf_counter() - exec_start_mono) * 1000.0, 2)
            self.perf.record_task_stage(
                task_id=task["id"],
                worker=wid,
                model=task["model"],
                status="paused" if did_post_split else status,
                cache_hit=False,
                queue_wait_ms=queue_wait_ms,
                classify_ms=classify_ms,
                preflight_ms=preflight_ms,
                db_ms=round(db_ms, 2),
                gen_ms=gen_ms,
                total_ms=total_ms,
                tokens=int(result.get("tokens") or 0),
                ttft_ms=None,
            )
            self._bump_state_version()
            if did_post_split:
                self.wake.set()
                self.scheduler.event.set()
            if prompt_tokens is not None and cached_tokens is not None:
                self.scheduler.record(cache_samples=1, prompt_tokens=prompt_tokens, cached_tokens=cached_tokens)
