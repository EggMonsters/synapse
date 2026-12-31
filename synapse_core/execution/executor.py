"""TaskExecutor: queue claiming, DAG & file-conflict guards, and staged execution pipeline."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Callable

import synapse_core.cache.affinity as affinity_mod
import synapse_core.cache.artifact_cache as artifact_cache_mod
import synapse_core.context.budget as budget_mod
import synapse_core.context.memory as memory_mod
import synapse_core.providers.config as provider_config
import synapse_core.providers.discovery as discovery_mod
import synapse_core.scheduling.rules as rules_mod
import synapse_core.solver.decompose as solver_decompose
import synapse_core.solver.errors as solver_errors
import synapse_core.solver.store as solver_store
import synapse_core.solver.strategies as solver_strategies
import synapse_core.storage.task_repository as task_repo
import synapse_core.verification.lab as lab_mod
from synapse_core.common import is_loopback_url, parse_json_list, utc_now

_RECALLED_RE = re.compile(r"^- \[#(\d+)\]", re.MULTILINE)


class TaskExecutor:
    """Claims ready non-conflicting tasks and drives the fencing-protected execution pipeline."""

    def __init__(
        self,
        engine: Any,
        *,
        available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
        resolve_provider_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        discover_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        recall_memory_fn: Callable[[sqlite3.Connection, dict[str, Any]], str] | None = None,
    ) -> None:
        self.engine = engine
        self._available_providers_fn = available_providers_fn
        self._resolve_provider_fn = resolve_provider_fn
        self._discover_fn = discover_fn
        self._recall_memory_fn = recall_memory_fn
        self.skip_counts: dict[int, int] = {}
        self.inflight_threads: set[threading.Thread] = set()

    def _avail(self, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return (self._available_providers_fn or provider_config.available)(config)

    def _resolve(self, config: dict[str, Any], wid: str) -> dict[str, Any]:
        return (self._resolve_provider_fn or provider_config.resolve)(config, wid)

    def _discover(self, provider: dict[str, Any]) -> dict[str, Any]:
        return (self._discover_fn or discovery_mod.discover)(provider)

    def _recall(self, db: sqlite3.Connection, task: dict[str, Any]) -> str:
        return (self._recall_memory_fn or memory_mod.recall)(db, task)

    def deps_ready(self, db: sqlite3.Connection, task: dict[str, Any]) -> bool:
        deps = parse_json_list(task.get("depends_on"))
        if not deps:
            return True
        placeholders = ",".join("?" for _ in deps)
        rows = db.execute(f"SELECT id,status FROM tasks WHERE id IN ({placeholders})", tuple(deps)).fetchall()
        by_id = {r["id"]: r["status"] for r in rows}
        return all(by_id.get(dep_id) == "passed" for dep_id in deps)

    def files_conflict(self, task: dict[str, Any], running_writes: set[str], running_reads: set[str]) -> bool:
        tw = set(task.get("write_files") or ())
        tr = set(task.get("read_files") or ())
        return bool((tw and (tw & (running_writes | running_reads))) or (tr and (tr & running_writes)))

    def running_file_sets(self, db: sqlite3.Connection) -> tuple[set[str], set[str]]:
        writes: set[str] = set()
        reads: set[str] = set()
        for row in db.execute("SELECT read_files,write_files FROM tasks WHERE status='running'").fetchall():
            writes.update(parse_json_list(row["write_files"]))
            reads.update(parse_json_list(row["read_files"]))
        return writes, reads

    def claim(self) -> dict[str, Any] | None:
        eng = self.engine
        pool = eng.pool
        reordered = False
        with pool.lock, eng.connect(True) as db:
            if eng.stopping.is_set():
                return None
            config = provider_config.load(db)
            items = self._avail(config)
            running_writes, running_reads = self.running_file_sets(db)
            usage_map = eng.repo.today_usage_map(db)
            profs = eng.repo.profiles(db)
            raw_rows = [
                task_repo.as_task(r)
                for r in db.execute(
                    "SELECT * FROM tasks WHERE status='queued' ORDER BY lab ASC, priority DESC, id ASC LIMIT 32"
                ).fetchall()
            ]
            ready_rows = [
                r for r in raw_rows if self.deps_ready(db, r) and not self.files_conflict(r, running_writes, running_reads)
            ]
            if not ready_rows:
                return None

            ordered = list(ready_rows)
            if (
                eng.cache_aware
                and pool.last_affinity
                and not ordered[0]["lab"]
                and ordered[0].get("mode") not in ("direct", "jev_only")
            ):
                cand, reordered = affinity_mod.select_next_task(ordered, pool.last_affinity, self.skip_counts)
                if cand is not None and cand["id"] != ordered[0]["id"]:
                    ordered = [cand] + [r for r in ordered if r["id"] != cand["id"]]

            chosen = None
            chosen_worker = None
            for idx, cand in enumerate(ordered):
                wid = pool.select_worker_for_task(config, cand, usage_map, profs, available_fn=self._avail)
                if wid is not None:
                    chosen, chosen_worker = cand, wid
                    if idx > 0:
                        reordered = False
                    break
            if chosen is None or chosen_worker is None:
                return None

            self.skip_counts.pop(chosen["id"], None)
            queued_ids = {r["id"] for r in raw_rows}
            for stale_id in list(self.skip_counts):
                if stale_id not in queued_ids:
                    self.skip_counts.pop(stale_id, None)

            w_cfg = items[chosen_worker]
            snap = pool.workers_info.get(chosen_worker, {})
            if not w_cfg["model"] and snap.get("online") and snap.get("url") == w_cfg["url"]:
                w_cfg["model"] = snap.get("id", "")
            cur = db.execute(
                """UPDATE tasks SET status='running', worker=?, model=?, revision=?,
                   fencing_token=COALESCE(fencing_token, 0) + 1, updated=?
                   WHERE id=? AND status='queued'""",
                (chosen_worker, w_cfg["model"], w_cfg["revision"], utc_now(), chosen["id"]),
            )
            if not cur.rowcount:
                return None
            token_row = db.execute("SELECT fencing_token FROM tasks WHERE id=?", (chosen["id"],)).fetchone()
            chosen["fencing_token"] = int(token_row["fencing_token"] or 1)
            chosen["worker"] = chosen_worker
            chosen["model"] = w_cfg["model"]
            chosen["revision"] = w_cfg["revision"]
            pool.active_by_worker[chosen_worker] += 1
            chosen["_slot_held"] = True
            if reordered:
                chosen["_reordered"] = True
            task = chosen

        if reordered:
            eng.scheduler.record(cache_reorders=1)
        eng._bump_state_version()
        eng.scheduler.event.set()
        return task

    def release_task_slot(self, task: dict[str, Any]) -> None:
        if task.pop("_slot_held", False):
            self.engine.pool.release_slot(task["worker"])

    def execute_and_release(self, task: dict[str, Any]) -> None:
        eng = self.engine
        wid = task["worker"]
        try:
            eng.execute(task)
        except Exception as exc:
            traceback.print_exc()
            eng.pool.record_failure(wid)
            with eng.connect(True) as db:
                fencing_token = int(task.get("fencing_token") or 0)
                err_msg = str(exc)[:1000] or type(exc).__name__
                changed = db.execute(
                    """UPDATE tasks SET status='failed',error=?,updated=?
                       WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                    (err_msg, utc_now(), task["id"], fencing_token),
                ).rowcount
                if changed:
                    solver_store.log_event(
                        db, "[ERROR]", f"任务 #{task['id']} 执行异常：{err_msg[:160]}",
                        level="error", task_id=task["id"], worker=wid,
                    )
            eng._bump_state_version()
        finally:
            self.release_task_slot(task)
            eng.wake.set()

    def join_inflight(self, timeout: float = 10) -> None:
        with self.engine.pool.lock:
            threads = list(self.inflight_threads)
        for th in threads:
            if th.is_alive():
                th.join(timeout=timeout)

    def run_loop(self) -> None:
        eng = self.engine
        try:
            while not eng.stopping.is_set():
                eng.wake.clear()
                with eng.connect() as db:
                    pool_mode = provider_config.load(db).get("pool_mode", "single")
                if pool_mode == "pool":
                    dispatched = 0
                    while not eng.stopping.is_set():
                        task = eng.claim()
                        if task is None:
                            break
                        dispatched += 1

                        def _runner(t_item: dict[str, Any]) -> None:
                            try:
                                self.execute_and_release(t_item)
                            finally:
                                with eng.pool.lock:
                                    self.inflight_threads.discard(threading.current_thread())

                        th = threading.Thread(target=_runner, args=(task,), daemon=True)
                        with eng.pool.lock:
                            self.inflight_threads.add(th)
                        th.start()
                    eng.wake.wait(1.0 if dispatched == 0 else 0.2)
                else:
                    task = eng.claim()
                    if task is None:
                        eng.wake.wait(5)
                        continue
                    self.execute_and_release(task)
        finally:
            self.join_inflight(timeout=3)
            eng.telemetry.stop(timeout=2.0)

    def _compute_queue_wait_ms(self, task: dict[str, Any]) -> tuple[float | None, int | None]:
        created_str = task.get("created") or ""
        if not created_str:
            return None, None
        try:
            created_dt = datetime.fromisoformat(created_str)
            val = round(max(0.0, (datetime.now(timezone.utc) - created_dt).total_seconds() * 1000.0), 2)
            return val, int(round(val))
        except ValueError:
            return None, None

    def _prepare_task_run(self, task: dict[str, Any], classification: str) -> tuple[dict[str, Any] | None, float]:
        eng = self.engine
        wid = task["worker"]
        fencing_token = int(task.get("fencing_token") or 0)
        strategy = task.get("strategy") or "direct"
        task_mode = task.get("mode") or "async"
        is_direct = task_mode == "direct"
        bypass_py_middleware = is_direct or task_mode == "jev_only"

        if not task["model"]:
            with eng.connect() as db:
                pending = self._resolve(provider_config.load(db), wid)
            if pending["url"] and not pending["model"]:
                detected = self._discover(pending)
                if not detected["online"]:
                    raise ValueError(detected["error"])
                task["model"] = detected["id"]

        t_db = time.perf_counter()
        parent_feedback = ""
        recalled = ""
        cached_artifact = None
        strategy_text = ""

        with eng.connect(True) as db:
            config = provider_config.load(db)
            strategy_mode = config.get("strategy_mode") or solver_strategies.DEFAULT_STRATEGY_MODE
            provider = self._resolve(config, wid)
            provider_is_local = is_loopback_url(provider.get("url") or "")
            if not provider["model"] and task["model"]:
                provider["model"] = task["model"]
                db.execute("UPDATE tasks SET model=? WHERE id=? AND fencing_token=?", (task["model"], task["id"], fencing_token))
            if provider["revision"] != task["revision"] or provider["model"] != task["model"]:
                raise ValueError("任务对应的模型配置已变更，请重新提交")

            if not provider["effort"]:
                task["selected"], reason = "default", "当前模型不区分推理强度"
            elif bypass_py_middleware:
                task["selected"] = task["effort"] if task["effort"] != "auto" else "low"
                reason = "无中间层直连（跳过 Python 路由/缓存/记忆）" if is_direct else "仅 Jev 决策（跳过 Python 路由/缓存/记忆）"
            else:
                task["selected"], reason = rules_mod.route(task, eng.repo.profiles(db))

            if config.get("pool_mode") == "pool":
                reason += f" · Worker {provider['name']}"
            if task.get("_reordered"):
                reason += " · 缓存亲和调度"
            if strategy != "direct" and not is_direct:
                reason += f" · 策略 {strategy}"
                root_id = task_repo.solver_chain_root_id(db, task)
                prior_attempts = solver_store.list_attempts(db, root_id)
                prior_attempt = prior_attempts[-1] if prior_attempts else None
                exp_note = ""
                if prior_attempt and prior_attempt.get("error_type"):
                    exp = solver_store.lookup_experience(
                        db, project=task.get("project") or "默认项目", kind=task["kind"],
                        error_type=prior_attempt["error_type"], model=task["model"], revision=task["revision"],
                    )
                    if exp:
                        exp_note = exp.get("note") or ""
                strategy_text = solver_strategies.strategy_directive(strategy, prior_attempt=prior_attempt, experience_note=exp_note)

            if task["parent"]:
                prior = task_repo.get_task(db, task["parent"])
                feedback = prior["evidence"] or prior["error"]
                parent_feedback = prior["output"][:5000] + "\n验收反馈：" + feedback[:1000]
            if eng.artifact_cache_enabled and not bypass_py_middleware:
                cached_artifact = artifact_cache_mod.lookup_artifact(db, task, base_dir=eng.base_dir)
            if cached_artifact:
                reason += f" · 工程结果缓存 #{cached_artifact['task_id']}"
            elif not bypass_py_middleware and provider_is_local and provider.get("project_memory", False):
                recalled = self._recall(db, task)
                if recalled:
                    recalled_ids = _RECALLED_RE.findall(recalled)
                    if recalled_ids:
                        reason += " · 参考 " + ",".join(f"#{i}" for i in recalled_ids)

            depth = task_repo.split_depth(db, task)
            changed = db.execute(
                """UPDATE tasks SET kind=?,selected=?,reason=?,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (task["kind"], task["selected"], classification + " · " + reason, utc_now(), task["id"], fencing_token),
            ).rowcount
            ctx_window = eng.pool.worker_context_window(wid, provider)

        db_ms = (time.perf_counter() - t_db) * 1000.0
        if not changed:
            return None, db_ms
        return {
            "provider": provider,
            "provider_is_local": provider_is_local,
            "strategy": strategy,
            "strategy_mode": strategy_mode,
            "strategy_text": strategy_text,
            "parent_feedback": parent_feedback,
            "recalled": recalled,
            "cached_artifact": cached_artifact,
            "ctx_window": ctx_window,
            "split_depth": depth,
            "is_direct": is_direct,
            "bypass_py_middleware": bypass_py_middleware,
            "fencing_token": fencing_token,
        }, db_ms

    def _run_preflight_gate(
        self, task: dict[str, Any], ctx: dict[str, Any], timings: dict[str, Any]
    ) -> bool:
        """Return True if preflight failed and execution should stop early."""
        eng = self.engine
        test_cmd = (task.get("test_command") or "").strip()
        if task["lab"] or not test_cmd:
            return False
        t_pf = time.perf_counter()
        pf = eng.verification.preflight_test_command(test_cmd)
        preflight_ms = round((time.perf_counter() - t_pf) * 1000.0, 2)
        timings["preflight_ms"] = preflight_ms
        if pf.get("ok", True):
            return False

        pf_err = pf.get("summary") or "测试目标预检失败"
        if pf.get("suggestions"):
            pf_err += "；" + "；".join(pf["suggestions"][:2])
        wid = task["worker"]
        t_db = time.perf_counter()
        with eng.connect(True) as db:
            changed = db.execute(
                """UPDATE tasks SET status='failed',error=?,ms=?,tokens=0,scored=0,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (pf_err, int(round(preflight_ms)), utc_now(), task["id"], ctx["fencing_token"]),
            ).rowcount
            if changed:
                root_id = task_repo.solver_chain_root_id(db, task)
                solver_store.record_attempt(
                    db, dict(task, id=root_id), strategy=ctx["strategy"], status="failed", error=pf_err,
                    output="", error_type="invalid_test_target", worker=wid, model=task["model"],
                    revision=task["revision"], context_hash=task.get("context_hash") or "",
                    ms=int(round(preflight_ms)), tokens=0, summary=pf_err[:240],
                    attempt_no=int(task.get("attempt_no") or 1),
                )
                solver_store.log_event(
                    db, "[PREFLIGHT_FAIL]", f"任务 #{task['id']} 测试目标预检失败：{pf_err[:180]}",
                    level="warn", task_id=task["id"], worker=wid,
                )
                eng._emit_telemetry(
                    {
                        "event_type": "task_execute", "project": task.get("project") or "默认项目",
                        "task_id": task["id"], "parent_id": task.get("parent"),
                        "attempt_no": int(task.get("attempt_no") or 1), "worker": wid,
                        "model": task["model"], "revision": task["revision"], "kind": task["kind"],
                        "strategy": ctx["strategy"], "strategy_mode": ctx["strategy_mode"],
                        "queue_wait_ms": timings["queue_wait_int"], "duration_ms": int(round(preflight_ms)),
                        "high_end_ai": 0, "cache_hit": 0, "status": "failed", "error_type": "invalid_test_target",
                    },
                    db=db,
                )
        timings["db_ms"] += (time.perf_counter() - t_db) * 1000.0
        if changed:
            eng.perf.record_task_stage(
                task_id=task["id"], worker=wid, model=task["model"], status="failed", cache_hit=False,
                queue_wait_ms=timings["queue_wait_ms"], classify_ms=timings["classify_ms"],
                preflight_ms=timings["preflight_ms"], db_ms=round(timings["db_ms"], 2), gen_ms=0.0,
                total_ms=round((time.perf_counter() - timings["start"]) * 1000.0, 2), tokens=0, ttft_ms=None,
            )
            eng._bump_state_version()
        return True

    def _handle_artifact_cache_hit(
        self, task: dict[str, Any], ctx: dict[str, Any], timings: dict[str, Any]
    ) -> bool:
        cached = ctx["cached_artifact"]
        if not cached:
            return False
        eng = self.engine
        wid = task["worker"]
        output = cached["output"]
        error = ""
        if task["checks"]:
            missing = [s.strip() for s in task["checks"].splitlines() if s.strip() not in output]
            if missing:
                error = "缺少必需内容：" + "、".join(missing)
        status = "failed" if error else "review"
        t_db = time.perf_counter()
        with eng.connect(True) as db:
            changed = db.execute(
                """UPDATE tasks SET status=?,output=?,ms=0,tokens=0,error=?,
                   scored=?,cache_hit=1,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (status, output, error, status != "review", utc_now(), task["id"], ctx["fencing_token"]),
            ).rowcount
            if changed:
                solver_store.log_event(
                    db, "[CACHE_HIT]", f"任务 #{task['id']} 命中工程结果缓存 #{cached['task_id']}",
                    level="info", task_id=task["id"], worker=wid,
                )
                eng._emit_telemetry(
                    {
                        "event_type": "task_execute", "project": task.get("project") or "默认项目",
                        "task_id": task["id"], "parent_id": task.get("parent"),
                        "attempt_no": int(task.get("attempt_no") or 1), "worker": wid,
                        "model": task["model"], "revision": task["revision"], "kind": task["kind"],
                        "strategy": ctx["strategy"], "strategy_mode": ctx["strategy_mode"],
                        "queue_wait_ms": timings["queue_wait_int"], "duration_ms": 0,
                        "high_end_ai": 0, "cache_hit": 1, "status": status,
                        "error_type": solver_errors.classify_error(error, output) if error else "",
                    },
                    db=db,
                )
        timings["db_ms"] += (time.perf_counter() - t_db) * 1000.0
        if changed:
            eng.scheduler.record(artifact_hits=1)
            eng.perf.record_task_stage(
                task_id=task["id"], worker=wid, model=task["model"], status=status, cache_hit=True,
                queue_wait_ms=timings["queue_wait_ms"], classify_ms=timings["classify_ms"],
                preflight_ms=timings["preflight_ms"], db_ms=round(timings["db_ms"], 2), gen_ms=0.0,
                total_ms=round((time.perf_counter() - timings["start"]) * 1000.0, 2), tokens=0, ttft_ms=None,
            )
            eng._bump_state_version()
        return True

    def _check_pre_generation_budget(
        self, task: dict[str, Any], ctx: dict[str, Any], timings: dict[str, Any]
    ) -> tuple[bool, str]:
        eng = self.engine
        if task["lab"] or ctx["is_direct"] or not eng.auto_split_enabled or ctx["split_depth"] >= eng.max_split_depth:
            return False, ""
        cap = 1536 if task["lab"] else 4096
        t_bgt = time.perf_counter()
        budget = budget_mod.estimate_output_tokens(task, max_tokens=cap, base_dir=eng.base_dir)
        timings["preflight_ms"] = round((timings["preflight_ms"] or 0.0) + (time.perf_counter() - t_bgt) * 1000.0, 2)
        if budget.get("oversized"):
            subtasks = solver_decompose.build_auto_subtasks(task, reason=budget["reason"])
            split_done = False
            t_db = time.perf_counter()
            with eng.connect(True) as db:
                still_mine = db.execute(
                    "SELECT 1 FROM tasks WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?",
                    (task["id"], ctx["fencing_token"]),
                ).fetchone()
                if still_mine:
                    eng._auto_split_task(db, task, subtasks, budget["reason"])
                    split_done = True
            timings["db_ms"] += (time.perf_counter() - t_db) * 1000.0
            if split_done:
                eng.perf.record_task_stage(
                    task_id=task["id"], worker=task["worker"], model=task["model"], status="paused", cache_hit=False,
                    queue_wait_ms=timings["queue_wait_ms"], classify_ms=timings["classify_ms"],
                    preflight_ms=timings["preflight_ms"], db_ms=round(timings["db_ms"], 2), gen_ms=0.0,
                    total_ms=round((time.perf_counter() - timings["start"]) * 1000.0, 2), tokens=0, ttft_ms=None,
                )
                eng._bump_state_version()
                eng.wake.set()
                eng.scheduler.event.set()
                return True, ""
        elif budget.get("warn"):
            return False, f"输出预算告警：{budget['estimated_output_tokens']}/{budget['max_tokens']}（{budget['ratio']:.0%}）"
        return False, ""

    def execute_body(self, task: dict[str, Any]) -> None:
        eng = self.engine
        exec_start_mono = time.perf_counter()
        queue_wait_ms, queue_wait_int = self._compute_queue_wait_ms(task)

        t_cls = time.perf_counter()
        task["kind"], classification = eng.scheduler.classify(task)
        classify_ms = round((time.perf_counter() - t_cls) * 1000.0, 2)

        ctx, db_ms = self._prepare_task_run(task, classification)
        if ctx is None:
            return
        timings: dict[str, Any] = {
            "start": exec_start_mono,
            "queue_wait_ms": queue_wait_ms,
            "queue_wait_int": queue_wait_int,
            "classify_ms": classify_ms,
            "preflight_ms": None,
            "db_ms": db_ms,
        }
        if self._run_preflight_gate(task, ctx, timings):
            return
        if self._handle_artifact_cache_hit(task, ctx, timings):
            return
        did_presplit, pre_budget_note = self._check_pre_generation_budget(task, ctx, timings)
        if did_presplit:
            return

        gen_task = dict(task)
        gen_task["_memory"] = ctx["recalled"]
        gen_task["_layered"] = False if ctx["bypass_py_middleware"] else eng.layered_prompt
        gen_task["_raw_direct"] = ctx["is_direct"]
        gen_task["_context_window"] = ctx["ctx_window"]
        if task.get("temperature") is not None:
            gen_task["_temperature"] = task["temperature"]
        if ctx["strategy_text"]:
            gen_task["prompt"] = f"{task['prompt']}\n\n{ctx['strategy_text']}"

        t_gen = time.perf_counter()
        result = eng._generate(gen_task, ctx["parent_feedback"], ctx["provider"])
        gen_wall_ms = round((time.perf_counter() - t_gen) * 1000.0, 2)
        gen_ms = float(result.get("ms") if result.get("ms") is not None else gen_wall_ms)
        eng.pool.record_success(task["worker"], task)

        self._persist_generation_outcome(task, ctx, result, pre_budget_note, gen_ms, timings)

    def _persist_generation_outcome(
        self,
        task: dict[str, Any],
        ctx: dict[str, Any],
        result: dict[str, Any],
        pre_budget_note: str,
        gen_ms: float,
        timings: dict[str, Any],
    ) -> None:
        eng = self.engine
        wid = task["worker"]
        fencing_token = ctx["fencing_token"]
        error = result["error"]
        output_text = result["output"]
        if not error and task["lab"]:
            error = lab_mod.grade(task["kind"], output_text)
        if not error and task["checks"]:
            missing = [s.strip() for s in task["checks"].splitlines() if s.strip() not in output_text]
            if missing:
                error = "缺少必需内容：" + "、".join(missing)

        signal_info = solver_errors.parse_worker_signal(output_text)
        signal_note = ""
        if signal_info["needs_decomposition"]:
            signal_note = "检测到拆分信号 NEEDS_DECOMPOSITION" + (f"：{signal_info['reason'][:120]}" if signal_info["reason"] else "")
        elif signal_info["blocked"]:
            signal_note = "检测到阻塞信号 BLOCKED" + (f"：{signal_info['reason'][:120]}" if signal_info["reason"] else "")

        status = "failed" if error else ("passed" if task["lab"] else "review")
        prompt_tokens = result.get("prompt_tokens")
        cached_tokens = result.get("cached_tokens")
        if type(prompt_tokens) is not int or prompt_tokens <= 0:
            prompt_tokens = None
        if type(cached_tokens) is not int or not prompt_tokens or not 0 <= cached_tokens <= prompt_tokens:
            cached_tokens = None
        extra_notes = [n for n in (pre_budget_note, result.get("budget_note") or "", signal_note) if n]
        finish_reason = str(result.get("finish_reason") or "").strip().lower()
        temp_val = task.get("temperature")
        attempt_summary = ""
        if temp_val is not None and float(temp_val) > 0:
            base_sum = error.splitlines()[0] if error else f"执行结束（状态：{status}）"
            attempt_summary = f"[temp={float(temp_val):g}] {base_sum}"[:240]

        did_post_split = False
        t_db_end = time.perf_counter()
        with eng.connect(True) as db:
            if extra_notes:
                db.execute(
                    "UPDATE tasks SET reason=reason || ? WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?",
                    (" · " + " · ".join(extra_notes), task["id"], fencing_token),
                )
            changed = db.execute(
                """UPDATE tasks SET status=?,output=?,ms=?,tokens=?,error=?,scored=?,
                   prompt_tokens=?,cached_tokens=?,updated=?
                   WHERE id=? AND status='running' AND COALESCE(fencing_token, 0)=?""",
                (status, output_text, result["ms"], result["tokens"], error,
                 status != "review", prompt_tokens, cached_tokens, utc_now(), task["id"], fencing_token),
            ).rowcount
            eng.repo.record_usage(db, wid, result.get("tokens") or 0)
            if changed:
                root_id = task_repo.solver_chain_root_id(db, task)
                attempt_row = solver_store.record_attempt(
                    db, dict(task, id=root_id), strategy=ctx["strategy"], status=status, error=error,
                    output=output_text, worker=wid, model=task["model"], revision=task["revision"],
                    context_hash=task.get("context_hash") or "", ms=result["ms"], tokens=result["tokens"],
                    summary=attempt_summary, attempt_no=int(task.get("attempt_no") or 1),
                )
                self._log_outcome_event(db, task, status, signal_info, signal_note, attempt_row, error, result["ms"], ctx["strategy"])
                total_tok = int(result.get("tokens") or 0)
                out_tok = result.get("completion_tokens")
                if type(out_tok) is not int or out_tok < 0:
                    out_tok = max(0, total_tok - prompt_tokens) if (prompt_tokens is not None and total_tok > 0) else (total_tok or None)
                eng._emit_telemetry(
                    {
                        "event_type": "task_execute", "project": task.get("project") or "默认项目",
                        "task_id": task["id"], "parent_id": task.get("parent"),
                        "attempt_no": int(task.get("attempt_no") or 1), "worker": wid,
                        "model": task["model"], "revision": task["revision"], "kind": task["kind"],
                        "strategy": ctx["strategy"], "strategy_mode": ctx["strategy_mode"],
                        "queue_wait_ms": timings["queue_wait_int"], "duration_ms": int(result.get("ms") or 0),
                        "input_tokens": prompt_tokens, "output_tokens": out_tok, "cached_tokens": cached_tokens,
                        "high_end_ai": 0 if ctx["provider_is_local"] else 1, "cache_hit": 0,
                        "status": status, "error_type": attempt_row.get("error_type") or "",
                    },
                    db=db,
                )
                if (
                    not task["lab"]
                    and eng.auto_split_enabled
                    and ctx["split_depth"] < eng.max_split_depth
                    and (finish_reason == "length" or signal_info["needs_decomposition"])
                ):
                    split_reason = (
                        "输出达到 token 上限（finish_reason=length），自动拆分子任务"
                        if finish_reason == "length"
                        else (signal_info["reason"] or "检测到 NEEDS_DECOMPOSITION 信号，自动拆分子任务")
                    )
                    subtasks = solver_decompose.build_auto_subtasks(dict(task, output=output_text), signal_info=signal_info, reason=split_reason)
                    eng._auto_split_task(db, task, subtasks, split_reason)
                    did_post_split = True
            else:
                solver_store.log_event(
                    db, "[FENCING_BLOCKED]", f"任务 #{task['id']} 过期租约（token={fencing_token}）写回被拦截",
                    level="warn", task_id=task["id"], worker=wid,
                )

        timings["db_ms"] += (time.perf_counter() - t_db_end) * 1000.0
        if changed:
            eng.perf.record_task_stage(
                task_id=task["id"], worker=wid, model=task["model"],
                status="paused" if did_post_split else status, cache_hit=False,
                queue_wait_ms=timings["queue_wait_ms"], classify_ms=timings["classify_ms"],
                preflight_ms=timings["preflight_ms"], db_ms=round(timings["db_ms"], 2), gen_ms=gen_ms,
                total_ms=round((time.perf_counter() - timings["start"]) * 1000.0, 2),
                tokens=int(result.get("tokens") or 0), ttft_ms=None,
            )
            eng._bump_state_version()
            if did_post_split:
                eng.wake.set()
                eng.scheduler.event.set()
            if prompt_tokens is not None and cached_tokens is not None:
                eng.scheduler.record(cache_samples=1, prompt_tokens=prompt_tokens, cached_tokens=cached_tokens)

    def _log_outcome_event(
        self, db, task, status, signal_info, signal_note, attempt_row, error, ms, strategy
    ) -> None:
        wid = task["worker"]
        if signal_info["needs_decomposition"]:
            solver_store.log_event(db, "[DECOMPOSE]", f"任务 #{task['id']} {signal_note}", level="warn", task_id=task["id"], worker=wid)
        elif status == "failed":
            solver_store.log_event(
                db, "[FAIL]", f"任务 #{task['id']} 执行失败（{attempt_row['error_type'] or 'unknown'}）：{error[:160]}",
                level="warn", task_id=task["id"], worker=wid,
            )
        elif status == "passed":
            solver_store.log_event(db, "[PASS]", f"任务 #{task['id']} 自动验收通过（{ms}ms）", level="info", task_id=task["id"], worker=wid)
        else:
            solver_store.log_event(db, "[REVIEW]", f"任务 #{task['id']} 进入待验收（{ms}ms，策略 {strategy}）", level="info", task_id=task["id"], worker=wid)
