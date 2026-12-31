"""Unified Engine coordinator composing Storage, WorkerPool, Scheduler, Lifecycle, Executor, and Verification."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

import synapse_core.cache.artifact_cache as artifact_cache_mod
import synapse_core.core.lifecycle as lifecycle_mod
import synapse_core.execution.executor as executor_mod
import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.config as provider_config
import synapse_core.providers.discovery as discovery_mod
import synapse_core.scheduling.scheduler as scheduler_mod
import synapse_core.scheduling.worker_pool as worker_pool_mod
import synapse_core.solver.planner as planner_mod
import synapse_core.solver.store as solver_store
import synapse_core.solver.strategies as solver_strategies
import synapse_core.storage.database as database_mod
import synapse_core.storage.task_repository as task_repo
import synapse_core.telemetry.perf_monitor as perf_monitor_mod
import synapse_core.telemetry.telemetry_core as telemetry_mod
import synapse_core.verification.service as verification_service_mod


class Engine:
    """Thin orchestration coordinator delegating work to focused Synapse subsystems."""

    def __init__(
        self,
        path: str | Path,
        base_dir: str | Path | None = None,
        *,
        available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
        resolve_provider_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        discover_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        judge_online_fn: Callable[[dict[str, Any]], bool] | None = None,
        generate_fn: Callable[..., dict[str, Any]] | None = None,
        decision_fn: Callable[..., tuple[str, float | None, int]] | None = None,
        recall_memory_fn: Callable[..., str] | None = None,
    ) -> None:
        self.db = database_mod.Database(path)
        self.path = self.db.path
        resolved = self.path.resolve()
        self.base_dir = (
            Path(base_dir).resolve()
            if base_dir is not None
            else (resolved.parent.parent if resolved.parent.name == ".synapse" else resolved.parent)
        )
        self._available_providers_fn = available_providers_fn
        self._resolve_provider_fn = resolve_provider_fn
        self._discover_fn = discover_fn
        self._judge_online_fn = judge_online_fn
        self._generate_fn = generate_fn

        self.perf = perf_monitor_mod.PerfMonitor()
        self.auto_split_enabled = True
        self.max_split_depth = 2
        self._state_version = 1
        self._state_cond = threading.Condition()
        self.wake = threading.Event()
        self.refresh = threading.Event()
        self.stopping = threading.Event()

        self.cache_aware = True
        self.layered_prompt = True
        self.artifact_cache_enabled = True

        self.repo = task_repo.TaskRepository(available_providers_fn=available_providers_fn)
        self.pool = worker_pool_mod.WorkerPool()
        self.scheduler = scheduler_mod.Scheduler(
            self,
            decision_fn=decision_fn,
            resolve_provider_fn=resolve_provider_fn,
            available_providers_fn=available_providers_fn,
        )
        self.verification = verification_service_mod.VerificationService(
            self.db, self.base_dir, artifact_cache_enabled_getter=lambda: self.artifact_cache_enabled
        )
        self.lifecycle = lifecycle_mod.TaskLifecycle(self, available_providers_fn=available_providers_fn)
        self.executor = executor_mod.TaskExecutor(
            self,
            available_providers_fn=available_providers_fn,
            resolve_provider_fn=resolve_provider_fn,
            discover_fn=discover_fn,
            recall_memory_fn=recall_memory_fn,
        )

        self.worker = threading.Thread(target=self.run, daemon=True)
        self.monitor_thread = threading.Thread(target=self.monitor, daemon=True)
        self.telemetry = telemetry_mod.TelemetryCollector(self.path, auto_start=False)

        self.db.init_schema(telemetry_init_fn=telemetry_mod.init)
        with self.connect() as db:
            config = provider_config.load(db)
            self.pool.init_from_config(config, available_fn=self._available_providers_fn)

    # ---- Backward-compatible property delegation to WorkerPool / Executor ----
    @property
    def info(self) -> dict[str, Any]:
        return self.pool.info

    @info.setter
    def info(self, value: dict[str, Any]) -> None:
        self.pool.info = value

    @property
    def jev(self) -> bool:
        return self.pool.jev

    @jev.setter
    def jev(self, value: bool) -> None:
        self.pool.jev = bool(value)

    @property
    def claim_lock(self) -> threading.Lock:
        return self.pool.lock

    @property
    def last_affinity(self) -> dict[str, Any] | None:
        return self.pool.last_affinity

    @last_affinity.setter
    def last_affinity(self, value: dict[str, Any] | None) -> None:
        self.pool.last_affinity = value

    @property
    def last_affinity_by_worker(self) -> dict[str, dict[str, Any]]:
        return self.pool.last_affinity_by_worker

    @property
    def active_by_worker(self):
        return self.pool.active_by_worker

    @property
    def worker_failures(self):
        return self.pool.worker_failures

    @property
    def worker_until(self) -> dict[str, float]:
        return self.pool.worker_until

    @property
    def workers_info(self) -> dict[str, dict[str, Any]]:
        return self.pool.workers_info

    @property
    def skip_counts(self) -> dict[int, int]:
        return self.executor.skip_counts

    @property
    def inflight_threads(self) -> set[threading.Thread]:
        return self.executor.inflight_threads

    # ---- Core connection & lifecycle threads ----
    def connect(self, write: bool = False):
        return self.db.connect(write=write)

    def start(self) -> None:
        self.telemetry.start()
        self.worker.start()
        self.scheduler.worker.start()
        self.monitor_thread.start()

    def _bump_state_version(self) -> None:
        with self._state_cond:
            self._state_version += 1
            self._state_cond.notify_all()

    def wait_for_state_change(self, since_version: int, timeout: float = 10.0) -> int:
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

    def stop(self, timeout: float = 5) -> None:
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

    def _emit_telemetry(self, record: dict[str, Any], db=None) -> None:
        safe = telemetry_mod.sanitize_record(record)
        emit_fn = getattr(self.telemetry, "emit", None)
        is_patched_emit = callable(emit_fn) and getattr(emit_fn, "__self__", None) is not self.telemetry
        if is_patched_emit or self.telemetry.stats()["running"]:
            self.telemetry.emit(safe)
            return
        if self.stopping.is_set():
            return
        cols = ",".join(telemetry_mod.TELEMETRY_COLUMNS)
        placeholders = ",".join("?" for _ in telemetry_mod.TELEMETRY_COLUMNS)
        row = tuple(safe[c] for c in telemetry_mod.TELEMETRY_COLUMNS)
        if db is not None:
            db.execute(f"INSERT INTO telemetry_records ({cols}) VALUES ({placeholders})", row)
        else:
            with self.connect(True) as conn:
                conn.execute(f"INSERT INTO telemetry_records ({cols}) VALUES ({placeholders})", row)

    # ---- Worker monitoring & snapshots ----
    def notify_providers_changed(self) -> None:
        with self.connect() as db:
            config = provider_config.load(db)
        self.pool.sync_providers(config, available_fn=self._available_providers_fn)
        self._bump_state_version()
        self.refresh.set()
        self.wake.set()
        self.scheduler.event.set()

    def monitor(self) -> None:
        while not self.stopping.is_set():
            self.refresh.clear()
            try:
                with self.connect() as db:
                    config = provider_config.load(db)
                self.pool.probe_once(
                    config,
                    available_fn=self._available_providers_fn,
                    resolve_fn=self._resolve_provider_fn,
                    discover_fn=self._discover_fn or discovery_mod.discover,
                    judge_online_fn=self._judge_online_fn or discovery_mod.judge_online,
                )
            except Exception as exc:
                self.pool.info = dict(id="", url="", online=False, context=0, error=str(exc), revision="", effort=False)
                self.pool.jev = False
            if not self.stopping.is_set():
                self.refresh.wait(12)

    def workers_snapshot(self, db, config: dict[str, Any]) -> list[dict[str, Any]]:
        return self.pool.snapshot(config, self.repo.today_usage_map(db), available_fn=self._available_providers_fn)

    def state(self) -> dict[str, Any]:
        with self.connect() as db:
            db.execute("BEGIN")
            config = provider_config.load(db)
            strategy_mode = config.get("strategy_mode", solver_strategies.DEFAULT_STRATEGY_MODE)
            tasks = self.repo.list_tasks(db, include_context=False)
            solver_snap = solver_store.snapshot(db, strategy_mode=strategy_mode)
            return dict(
                model=self.info,
                jev=self.jev,
                tasks=tasks,
                profiles=self.repo.profiles(db),
                pool_mode=config.get("pool_mode", "single"),
                workers=self.workers_snapshot(db, config),
                scheduler=self.scheduler.snapshot(db, config),
                strategy_mode=strategy_mode,
                local_only_projects=list(config.get("local_only_projects") or []),
                high_end_daily_budget=int(config.get("high_end_daily_budget") or 0),
                solver=solver_snap,
                buffer=planner_mod.buffer_status(db),
                events=solver_store.recent_events(db, limit=25),
                escalations_open=solver_snap["open_escalations"],
                state_version=self._state_version,
            )

    def perf_snapshot(self, sample_hw: bool = True) -> dict[str, Any]:
        with self.connect() as db:
            config = provider_config.load(db)
            workers_live = self.workers_snapshot(db, config)
            cache_health = artifact_cache_mod.verify_artifact_cache(db, base_dir=self.base_dir)
            buf = planner_mod.buffer_status(db)
            queue_summary = {
                "ready": buf["ready_count"], "blocked": buf["blocked_count"], "queued": buf["queued_count"],
                "running": buf["running_count"], "paused": buf["paused_count"], "escalated": buf["escalated_count"],
                "review": buf["review_count"], "passed": buf["passed_count"], "failed": buf["failed_count"],
            }
            recent_events = solver_store.recent_events(db, limit=15)
        return self.perf.snapshot(
            sample_hw=bool(sample_hw),
            extra={"workers_live": workers_live, "cache_health": cache_health, "queue_summary": queue_summary, "recent_events": recent_events},
        )

    # ---- Lifecycle & Planning delegation ----
    def _auto_split_task(self, db, task, subtasks, reason):
        return self.lifecycle.auto_split_task(db, task, subtasks, reason)

    def submit(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.lifecycle.submit(data)

    def benchmark(self, data: dict[str, Any]) -> dict[str, list[int]]:
        return self.lifecycle.benchmark(data)

    def action(self, task_id: int, action: str, data: dict[str, Any] | None) -> dict[str, Any]:
        return self.lifecycle.action(task_id, action, data)

    def import_plan(self, blueprint: dict[str, Any], supersede_previous: bool = True, close_open_requests: bool = True) -> dict[str, Any]:
        return self.lifecycle.import_plan(blueprint, supersede_previous=supersede_previous, close_open_requests=close_open_requests)

    def list_plans(self, project: str | None = None, status: str | None = None, level: str | None = None) -> list[dict[str, Any]]:
        return self.lifecycle.list_plans(project=project, status=status, level=level)

    def list_plan_requests(self, status: str = "open", project: str | None = None) -> list[dict[str, Any]]:
        return self.lifecycle.list_plan_requests(status=status, project=project)

    def buffer_status(self, project: str | None = None, target: int = 10, low_watermark: int = 3) -> dict[str, Any]:
        return self.lifecycle.buffer_status(project=project, target=target, low_watermark=low_watermark)

    def replenish_plan(self, project: str, target: int = 10, low_watermark: int = 3, reason: str | None = None) -> dict[str, Any]:
        return self.lifecycle.replenish_plan(project, target=target, low_watermark=low_watermark, reason=reason)

    def list_escalations(self, status: str | None = None, project: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.lifecycle.list_escalations(status=status, project=project, limit=limit)

    def resolve_escalation(self, esc_id: int, resolution: str, status: str = "resolved", resume_tasks: bool = False) -> dict[str, Any]:
        return self.lifecycle.resolve_escalation(esc_id, resolution, status=status, resume_tasks=resume_tasks)

    def recent_events(self, limit: int = 50, task_id: int | None = None, level: str | None = None, event_type: str | None = None) -> list[dict[str, Any]]:
        return self.lifecycle.recent_events(limit=limit, task_id=task_id, level=level, event_type=event_type)

    def add_adr(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.lifecycle.add_adr(data)

    def list_adrs(self, project: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.lifecycle.list_adrs(project=project, limit=limit)

    # ---- Verification & Analytics delegation ----
    def recover(self, prune_orphans: bool = False, worktrees_dir=None, interrupted_action: str = "failed") -> dict[str, Any]:
        return self.verification.recover(prune_orphans=prune_orphans, worktrees_dir=worktrees_dir, interrupted_action=interrupted_action)

    def invalidate(self, changed_files: list[str], apply: bool = False, project: str | None = None, reason: str | None = None) -> dict[str, Any]:
        return self.verification.invalidate(changed_files, apply=apply, project=project, reason=reason)

    def analytics(self, filters: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.telemetry.stats()["running"]:
            self.telemetry.flush(timeout=1.5)
        ctx_windows = self.pool.live_context_windows()
        with self.connect() as db:
            return telemetry_mod.compute_analytics(db, filters=filters, context_windows=ctx_windows)

    def export_analytics(self, fmt: str = "json", filters: dict[str, Any] | None = None):
        if self.telemetry.stats()["running"]:
            self.telemetry.flush(timeout=1.5)
        ctx_windows = self.pool.live_context_windows()
        with self.connect() as db:
            return telemetry_mod.export_records(db, fmt=fmt, filters=filters, context_windows=ctx_windows)

    # ---- Execution delegation ----
    def deps_ready(self, db, task: dict[str, Any]) -> bool:
        return self.executor.deps_ready(db, task)

    def claim(self) -> dict[str, Any] | None:
        return self.executor.claim()

    def _release_slot(self, worker_id: str) -> None:
        self.pool.release_slot(worker_id)

    def _release_task_slot(self, task: dict[str, Any]) -> None:
        self.executor.release_task_slot(task)

    def _execute_and_release(self, task: dict[str, Any]) -> None:
        self.executor.execute_and_release(task)

    def join_inflight(self, timeout: float = 10) -> None:
        self.executor.join_inflight(timeout=timeout)

    def run(self) -> None:
        self.executor.run_loop()

    def execute(self, task: dict[str, Any]) -> None:
        try:
            self._execute_body(task)
        finally:
            self._release_task_slot(task)

    def _generate(self, task: dict[str, Any], parent_feedback: str, provider: dict[str, Any]) -> dict[str, Any]:
        """Allow an isolated experiment engine to meter its own generation calls."""
        fn = self._generate_fn or adapter_mod.generate
        return fn(task, parent_feedback, provider)

    def _execute_body(self, task: dict[str, Any]) -> None:
        self.executor.execute_body(task)
