"""SQLite Task, Profile, Worker Usage, and ADR repository operations."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict, deque
from typing import Any, Callable

import synapse_core.cache.prefix as prefix_mod
import synapse_core.providers.config as provider_config
import synapse_core.scheduling.rules as rules_mod
import synapse_core.solver.strategies as solver_strategies
from synapse_core.common import clean_path_list, parse_json_list, today_utc, utc_now


def clean_dep_list(raw: Any, limit: int = 30) -> list[int]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError("depends_on 必须是整数任务编号列表") from exc
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError(f"depends_on 必须是最多 {limit} 项的整数列表")
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if type(item) is not int or item <= 0:
            raise ValueError("depends_on 中的任务编号必须是正整数")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def field(data: dict[str, Any], name: str, limit: int, default: str = "") -> str:
    value = data.get(name, default)
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name} 必须是长度不超过 {limit} 的文本")
    return value.strip()


def as_task(row: Any, include_context: bool = True) -> dict[str, Any]:
    """Hydrate a SQLite ``tasks`` row into a normalized Python task dict."""
    item = dict(row, lab=bool(row["lab"]))
    if "no_cache" in item:
        item["no_cache"] = bool(item["no_cache"])
    if "cache_hit" in item:
        item["cache_hit"] = bool(item["cache_hit"])
    item["read_files"] = parse_json_list(item.get("read_files"))
    item["write_files"] = parse_json_list(item.get("write_files"))
    item["depends_on"] = parse_json_list(item.get("depends_on"))
    item["fencing_token"] = int(item.get("fencing_token") or 0)
    item["strategy"] = item.get("strategy") or "direct"
    item["attempt_no"] = int(item.get("attempt_no") or 1)
    item["arch_version"] = item.get("arch_version") or "v1"
    raw_temp = item.get("temperature")
    item["temperature"] = float(raw_temp) if raw_temp is not None else None
    ctx = item.get("context") or ""
    item["context_chars"] = len(ctx)
    item["context_files"] = list(prefix_mod.extract_files(ctx))
    if not include_context:
        item["context"] = ""
    return item


def get_task(db: sqlite3.Connection, task_id: int) -> dict[str, Any]:
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise KeyError("任务不存在")
    return as_task(row)


def solver_chain_root_id(db: sqlite3.Connection, task: dict[str, Any]) -> int:
    """Walk parent chain while task is a retry/solve continuation (``attempt_no > 1``)."""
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


def split_depth(db: sqlite3.Connection, task: dict[str, Any]) -> int:
    """Count decomposition hops along parent chain (ignoring ``attempt_no > 1`` retries)."""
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


def downstream_dependents(db: sqlite3.Connection, seed_ids: Any) -> list[int]:
    """Return sorted IDs of active/blocked tasks that transitively depend on ``seed_ids``."""
    seeds = {int(i) for i in seed_ids if i is not None}
    if not seeds:
        return []
    rows = db.execute("SELECT id, depends_on FROM tasks WHERE status NOT IN ('passed', 'cancelled')").fetchall()
    dependents: dict[int, list[int]] = defaultdict(list)
    for row in rows:
        tid = int(row["id"])
        for dep in parse_json_list(row["depends_on"]):
            try:
                dependents[int(dep)].append(tid)
            except (TypeError, ValueError):
                continue
    visited = set(seeds)
    found: set[int] = set()
    q = deque(sorted(seeds))
    while q:
        cur = q.popleft()
        for child in dependents.get(cur, ()):
            if child not in visited:
                visited.add(child)
                found.add(child)
                q.append(child)
    return sorted(found)


def profiles(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Aggregate empirical pass rates and latencies for scored non-cached tasks."""
    rows = db.execute(
        """
        SELECT model,revision,kind,selected AS effort,count(*) AS total,
               sum(status='passed') AS passed, round(avg(ms)) AS avg_ms,
               sum(tokens) AS tokens,sum(lab) AS lab_count
        FROM tasks WHERE scored=1 AND COALESCE(cache_hit,0)=0
        GROUP BY model,revision,kind,selected ORDER BY model,revision,kind,avg_ms
        """
    )
    return [dict(row) for row in rows]


def _parse_temperature(raw_temp: Any) -> float | None:
    if raw_temp is None or raw_temp == "":
        return None
    if isinstance(raw_temp, bool):
        raise ValueError("temperature 必须是 0 至 2 之间的数值")
    try:
        temperature = float(raw_temp)
    except (TypeError, ValueError) as exc:
        raise ValueError("temperature 必须是 0 至 2 之间的数值") from exc
    if not math.isfinite(temperature) or not 0.0 <= temperature <= 2.0:
        raise ValueError("temperature 必须是 0 至 2 之间的数值")
    return temperature


def insert_task(
    db: sqlite3.Connection,
    data: dict[str, Any],
    benchmark: bool = False,
    *,
    available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Validate and insert one task contract row into ``tasks``."""
    config = provider_config.load(db)
    items = (available_providers_fn or provider_config.available)(config)
    preferred_worker = field(data, "preferred_worker", 64, "")
    if (
        not preferred_worker
        and isinstance(data.get("worker"), str)
        and data.get("worker") in items
        and items[data["worker"]]["protocol"] == "chat"
        and data.get("pin_worker")
    ):
        preferred_worker = data["worker"]
    if preferred_worker and (preferred_worker not in items or items[preferred_worker]["protocol"] != "chat"):
        raise ValueError(f"指定的执行模型不可用：{preferred_worker}")
    worker_id = preferred_worker or config["worker"]
    judge_id = config["judge"]
    worker = items[worker_id]

    prompt = field(data, "prompt", 12000)
    if not prompt:
        raise ValueError("请填写任务内容")
    kind = field(data, "kind", 16, "auto")
    effort = field(data, "effort", 16, "auto")
    allowed_efforts = (*rules_mod.EFFORTS, "auto") if worker["effort"] else (*rules_mod.EFFORTS, "auto", "default")
    if kind not in (*rules_mod.KINDS, "auto") or effort not in allowed_efforts:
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

    read_files = clean_path_list(data.get("read_files"), "read_files")
    write_files = clean_path_list(data.get("write_files"), "write_files")
    depends_on = clean_dep_list(data.get("depends_on"))
    for dep_id in depends_on:
        get_task(db, dep_id)

    target_function = field(data, "target_function", 400)
    test_command = field(data, "test_command", 500)
    title = field(data, "title", 160) or prompt.splitlines()[0][:60]
    checks = field(data, "checks", 1500)
    shared_context = prefix_mod.normalize_context(field(data, "context", 36000))
    ctx_hash = prefix_mod.context_hash(shared_context)

    priority = data.get("priority", 0)
    if type(priority) is not int or not -5 <= priority <= 10:
        raise ValueError("priority 必须是 -5 至 10 的整数")
    no_cache = 1 if data.get("no_cache") else 0

    strategy = field(data, "strategy", 64, "direct") or "direct"
    if strategy not in solver_strategies.STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")
    attempt_no = data.get("attempt_no", 1)
    if attempt_no is None:
        attempt_no = 1
    if type(attempt_no) is not int or not 1 <= attempt_no <= 100:
        raise ValueError("attempt_no 必须是 1 至 100 的整数")

    arch_version = field(data, "arch_version", 64, "v1") or "v1"
    temperature = _parse_temperature(data.get("temperature"))
    task_mode = field(data, "mode", 16, "") or config["mode"]
    if task_mode not in provider_config.SCHEDULING_MODES:
        raise ValueError("调度模式无效，仅支持 async、sync、rules、jev_only 或 direct")

    stamp = utc_now()
    cursor = db.execute(
        """
        INSERT INTO tasks (title,prompt,kind,effort,project,checks,parent,lab,created,updated,
                           model,worker,judge,mode,deadline,revision,context,context_hash,
                           priority,no_cache,read_files,write_files,target_function,
                           depends_on,test_command,preferred_worker,
                           fencing_token,strategy,attempt_no,arch_version,temperature)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)
        """,
        (
            title, prompt, kind, effort, project or "默认项目", checks, parent, benchmark,
            stamp, stamp, worker["model"], worker_id, judge_id, task_mode, config["timeout"],
            worker["revision"], shared_context, ctx_hash, priority, no_cache,
            json.dumps(read_files, ensure_ascii=False), json.dumps(write_files, ensure_ascii=False),
            target_function, json.dumps(depends_on), test_command, preferred_worker,
            strategy, attempt_no, arch_version, temperature,
        ),
    )
    return get_task(db, int(cursor.lastrowid))


class TaskRepository:
    """Data-access facade over Synapse's SQLite tasks, usage, and ADR tables."""

    def __init__(
        self,
        *,
        available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self._available_providers_fn = available_providers_fn

    def get_task(self, db: sqlite3.Connection, task_id: int) -> dict[str, Any]:
        return get_task(db, task_id)

    def list_tasks(self, db: sqlite3.Connection, *, include_context: bool = False) -> list[dict[str, Any]]:
        return [as_task(row, include_context=include_context) for row in db.execute("SELECT * FROM tasks ORDER BY id DESC")]

    def insert(self, db: sqlite3.Connection, data: dict[str, Any], benchmark: bool = False) -> dict[str, Any]:
        return insert_task(db, data, benchmark=benchmark, available_providers_fn=self._available_providers_fn)

    def profiles(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        return profiles(db)

    def today_usage_map(self, db: sqlite3.Connection) -> dict[str, dict[str, int]]:
        rows = db.execute("SELECT worker,tokens,calls FROM worker_usage WHERE day=?", (today_utc(),)).fetchall()
        return {r["worker"]: {"tokens": int(r["tokens"] or 0), "calls": int(r["calls"] or 0)} for r in rows}

    def record_usage(self, db: sqlite3.Connection, worker_id: str, tokens: int) -> None:
        db.execute(
            """
            INSERT INTO worker_usage (day, worker, tokens, calls) VALUES (?, ?, ?, 1)
            ON CONFLICT(day, worker) DO UPDATE SET tokens=tokens+excluded.tokens, calls=calls+1
            """,
            (today_utc(), worker_id, max(0, int(tokens or 0))),
        )

    def add_adr(self, db: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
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
        cur = db.execute(
            """INSERT INTO adrs (project, version, title, decision, rationale, alternatives, revisit_when, created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (project, version, title, decision, rationale, alternatives, revisit_when, utc_now()),
        )
        return dict(db.execute("SELECT * FROM adrs WHERE id=?", (cur.lastrowid,)).fetchone())

    def list_adrs(self, db: sqlite3.Connection, project: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 100), 500))
        if project:
            rows = db.execute("SELECT * FROM adrs WHERE project=? ORDER BY id DESC LIMIT ?", (project.strip(), lim)).fetchall()
        else:
            rows = db.execute("SELECT * FROM adrs ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
        return [dict(r) for r in rows]
