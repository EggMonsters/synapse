"""TaskLifecycle: task state transitions, auto-splitting, Solver actions, plans, and escalations."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

import synapse_core.providers.config as provider_config
import synapse_core.scheduling.rules as rules_mod
import synapse_core.solver.decompose as solver_decompose
import synapse_core.solver.errors as solver_errors
import synapse_core.solver.escalation as solver_escalation
import synapse_core.solver.planner as planner_mod
import synapse_core.solver.progress as solver_progress
import synapse_core.solver.store as solver_store
import synapse_core.solver.strategies as solver_strategies
import synapse_core.storage.task_repository as task_repo
import synapse_core.verification.lab as lab_mod
from synapse_core.common import append_reason, parse_json_list, utc_now


class TaskLifecycle:
    """Manages task submission, state transitions, auto-split, plans, escalations, and ADRs."""

    def __init__(
        self,
        engine: Any,
        *,
        available_providers_fn: Callable[[dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.engine = engine
        self._available_providers_fn = available_providers_fn

    def _avail(self, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return (self._available_providers_fn or provider_config.available)(config)

    def _insert(self, db: sqlite3.Connection, data: dict[str, Any], benchmark: bool = False) -> dict[str, Any]:
        return self.engine.repo.insert(db, data, benchmark=benchmark)

    def submit(self, data: dict[str, Any]) -> dict[str, Any]:
        eng = self.engine
        with eng.connect(True) as db:
            task = self._insert(db, data)
        eng._bump_state_version()
        eng.wake.set()
        eng.scheduler.event.set()
        return task

    def benchmark(self, data: dict[str, Any]) -> dict[str, list[int]]:
        eng = self.engine
        effort = task_repo.field(data, "effort", 16, "low")
        ids: list[int] = []
        with eng.connect(True) as db:
            config = provider_config.load(db)
            worker = self._avail(config)[config["worker"]]
            if not worker["effort"]:
                if effort not in (*rules_mod.EFFORTS, "all", "auto", "default"):
                    raise ValueError("请选择要评估的强度")
                choices = ["auto"]
            else:
                if effort != "all" and effort not in rules_mod.EFFORTS:
                    raise ValueError("请选择要评估的强度")
                choices = list(rules_mod.EFFORTS) if effort == "all" else [effort]
            for choice in choices:
                for kind, (title, prompt) in lab_mod.CASES.items():
                    task = self._insert(db, dict(kind=kind, title=title, prompt=prompt, project="能力评估", effort=choice), True)
                    ids.append(task["id"])
        eng._bump_state_version()
        eng.wake.set()
        eng.scheduler.event.set()
        return {"ids": ids}

    def auto_split_task(self, db: sqlite3.Connection, task: dict[str, Any], subtasks: list[dict[str, Any]], reason: str) -> dict[str, Any]:
        parent_id = int(task["id"])
        split_res = planner_mod.split_task_into_subtasks(db, self._insert, task, subtasks)
        child_ids = list(split_res["child_ids"])
        child_set = set(child_ids)

        depended_inside: set[int] = set()
        for cid in child_ids:
            crow = db.execute("SELECT depends_on FROM tasks WHERE id=?", (cid,)).fetchone()
            if crow:
                for dep_id in parse_json_list(crow["depends_on"]):
                    if dep_id in child_set:
                        depended_inside.add(dep_id)
        leaf_ids = [cid for cid in child_ids if cid not in depended_inside] or [child_ids[-1]]

        stamp = utc_now()
        rebound_ids: list[int] = []
        downstream_rows = db.execute(
            "SELECT id, depends_on FROM tasks WHERE status IN ('queued', 'paused') AND id != ?",
            (parent_id,),
        ).fetchall()
        for drow in downstream_rows:
            did = int(drow["id"])
            if did in child_set:
                continue
            deps = parse_json_list(drow["depends_on"])
            if parent_id in deps:
                new_deps = []
                seen_d: set[int] = set()
                for d in deps:
                    for r in (leaf_ids if d == parent_id else [d]):
                        if r not in seen_d:
                            seen_d.add(r)
                            new_deps.append(r)
                db.execute("UPDATE tasks SET depends_on=?, updated=? WHERE id=?", (json.dumps(new_deps), stamp, did))
                rebound_ids.append(did)

        child_desc = ", ".join(f"#{cid}" for cid in child_ids)
        clean_reason = (reason or "任务自动拆分").strip()
        split_note = f"已自动拆分为子任务 {child_desc}（原因：{clean_reason}）"
        cur_row = db.execute("SELECT reason FROM tasks WHERE id=?", (parent_id,)).fetchone()
        new_reason = append_reason((cur_row["reason"] if cur_row else task.get("reason")) or "", split_note)
        db.execute("UPDATE tasks SET status='paused', reason=?, updated=? WHERE id=?", (new_reason, stamp, parent_id))
        solver_store.log_event(
            db, "[AUTO_SPLIT]",
            f"任务 #{parent_id} 自动拆分为 {child_desc}（原因：{clean_reason[:160]}，重绑下游 {len(rebound_ids)} 项）",
            level="info", task_id=parent_id, worker=task.get("worker") or "",
        )
        return {**split_res, "leaf_ids": leaf_ids, "rebound_ids": rebound_ids, "reason": split_note}

    def enrich_escalation_unblocks(self, db: sqlite3.Connection, esc: dict[str, Any], seed_ids: Any = None, persist: bool = False) -> dict[str, Any]:
        ids = set(seed_ids or ()) | set(esc.get("task_ids") or ())
        downstream_ids = task_repo.downstream_dependents(db, ids)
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
                    (json.dumps(report, ensure_ascii=False), utc_now(), int(esc["id"])),
                )
                esc["report"] = report
                esc["report_markdown"] = report.get("markdown", "")
            elif esc.get("status") != "open" and "unblocks_count" in report:
                count = int(report.get("unblocks_count") or 0)
                downstream_ids = list(report.get("downstream_task_ids") or [])
        esc["unblocks_count"] = count
        esc["downstream_task_ids"] = downstream_ids
        return esc

    def _action_retry(self, db: sqlite3.Connection, task: dict[str, Any]) -> dict[str, Any]:
        retry_data = dict(task)
        if not task["lab"] and task["output"] and task["scored"]:
            retry_data["parent"] = task["id"]
        if task["status"] == "failed":
            retry_data["attempt_no"] = min(100, int(task.get("attempt_no") or 1) + 1)
        return self._insert(db, retry_data, task["lab"])

    def _action_cancel(self, db: sqlite3.Connection, task_id: int) -> dict[str, Any]:
        db.execute("UPDATE tasks SET status='cancelled',updated=? WHERE id=?", (utc_now(), task_id))
        result = task_repo.get_task(db, task_id)
        solver_store.log_event(db, "[CANCEL]", f"任务 #{task_id} 已取消", level="info", task_id=task_id, worker=result["worker"])
        return result

    def _action_pause(self, db: sqlite3.Connection, task: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        note = task_repo.field(data, "reason", 500, "")
        new_reason = append_reason(task.get("reason") or "", note) if note else (task.get("reason") or "")
        db.execute("UPDATE tasks SET status='paused',reason=?,updated=? WHERE id=?", (new_reason, utc_now(), task["id"]))
        result = task_repo.get_task(db, task["id"])
        solver_store.log_event(
            db, "[PAUSE]", f"任务 #{task['id']} 已暂停" + (f"：{note}" if note else ""),
            level="info", task_id=task["id"], worker=result["worker"],
        )
        return result

    def _action_resume(self, db: sqlite3.Connection, task: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        note = task_repo.field(data, "reason", 500, "")
        new_reason = append_reason(task.get("reason") or "", note) if note else (task.get("reason") or "")
        db.execute("UPDATE tasks SET status='queued',reason=?,updated=? WHERE id=?", (new_reason, utc_now(), task["id"]))
        result = task_repo.get_task(db, task["id"])
        solver_store.log_event(
            db, "[RESUME]", f"任务 #{task['id']} 已恢复入队" + (f"：{note}" if note else ""),
            level="info", task_id=task["id"], worker=result["worker"],
        )
        return result

    def _action_solve(self, db: sqlite3.Connection, task: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        eng = self.engine
        task_id = task["id"]
        status = task["status"]
        config = provider_config.load(db)
        strategy_mode = data.get("strategy_mode") or config.get("strategy_mode") or solver_strategies.DEFAULT_STRATEGY_MODE
        solver_strategies.mode_policy(strategy_mode)
        root_id = task_repo.solver_chain_root_id(db, task)
        if not solver_store.list_attempts(db, root_id):
            solver_store.record_attempt(
                db, dict(task, id=root_id), strategy=task.get("strategy") or "direct", status=status,
                error=task.get("error") or task.get("evidence") or "", output=task.get("output") or "",
                attempt_no=int(task.get("attempt_no") or 1),
            )
        progress = solver_progress.evaluate_progress(db, root_id)
        can_decompose = bool(eng.auto_split_enabled and task_repo.split_depth(db, task) < eng.max_split_depth)
        step = solver_progress.choose_next_step(
            db, dict(task, id=root_id), strategy_mode=strategy_mode, jev_hint=data.get("jev_hint"),
            can_decompose=can_decompose, allow_temp_fallback=True,
        )

        if step["action"] == "retry":
            child_data = dict(task)
            child_data["strategy"] = step["strategy"]
            child_data["attempt_no"] = min(100, int(task.get("attempt_no") or 1) + 1)
            child_data["no_cache"] = True
            child_data["temperature"] = step.get("temperature")
            can_link_parent = bool(task["output"] or (status == "failed" and (task["error"] or task["evidence"])))
            if can_link_parent:
                child_data["parent"] = task_id
            else:
                child_data.pop("parent", None)
            child = self._insert(db, child_data, task["lab"])
            if not can_link_parent:
                db.execute("UPDATE tasks SET parent=? WHERE id=?", (task_id, child["id"]))
                child = task_repo.get_task(db, child["id"])
            solver_store.log_event(
                db, "[SOLVE]", f"任务 #{task_id} 切换策略 {step['strategy']} -> #{child['id']}：{step['reason']}",
                level="info", task_id=child["id"], worker=child["worker"],
            )
            return {**child, "solver_action": "retry", "progress": progress, "decision": step, "task": child}

        if step["action"] == "decompose" and can_decompose:
            try:
                sig_info = solver_errors.parse_worker_signal(task.get("output") or "")
                subtasks = solver_decompose.build_auto_subtasks(task, signal_info=sig_info, reason=step["reason"])
                split_res = self.auto_split_task(db, task, subtasks, step["reason"])
                updated_task = task_repo.get_task(db, task_id)
                return {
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
            except Exception:
                pass

        return self._escalate_after_solve(db, task, root_id, strategy_mode, progress, step)

    def _escalate_after_solve(
        self, db: sqlite3.Connection, task: dict[str, Any], root_id: int,
        strategy_mode: str, progress: dict[str, Any], step: dict[str, Any],
    ) -> dict[str, Any]:
        eng = self.engine
        task_id = task["id"]
        downstream_ids = task_repo.downstream_dependents(db, {task_id, root_id})
        unblocks_count = len(downstream_ids)
        esc_reason = step["reason"] + (f"（解除下游阻塞任务数：{unblocks_count}）" if unblocks_count > 0 else "")
        new_reason = append_reason(task.get("reason") or "", esc_reason)
        db.execute("UPDATE tasks SET status='escalated',reason=?,updated=? WHERE id=?", (new_reason, utc_now(), task_id))
        updated_task = task_repo.get_task(db, task_id)
        attempts = solver_store.list_attempts(db, root_id)
        err_type = (
            (attempts[-1].get("error_type") if attempts else "")
            or solver_errors.classify_error(task.get("error") or task.get("evidence") or "", task.get("output") or "")
        )
        if root_id != task_id:
            solver_escalation.escalate_task(db, dict(updated_task, id=root_id), reason=esc_reason, error_type=err_type)
        esc = solver_escalation.escalate_task(db, updated_task, reason=esc_reason, error_type=err_type)
        self.enrich_escalation_unblocks(db, esc, seed_ids={task_id, root_id}, persist=True)
        if progress.get("loop_detected"):
            solver_store.log_event(
                db, "[LOOP_GUARD]", f"任务 #{task_id} 触发循环保护：{progress['reason']}",
                level="warn", task_id=task_id, worker=updated_task["worker"],
            )
        solver_store.log_event(
            db, "[ESCALATE]", f"任务 #{task_id} 升级处理（工单 #{esc['id']}，解除下游阻塞 {unblocks_count}）：{step['reason']}",
            level="warn", task_id=task_id, worker=updated_task["worker"],
        )
        eng._emit_telemetry(
            {
                "event_type": "loop_guard" if progress.get("loop_detected") else "escalate",
                "project": updated_task["project"], "task_id": task_id, "parent_id": updated_task.get("parent"),
                "attempt_no": updated_task.get("attempt_no", 1), "worker": updated_task["worker"],
                "model": updated_task["model"], "revision": updated_task["revision"], "kind": updated_task["kind"],
                "strategy": updated_task.get("strategy") or "direct", "strategy_mode": strategy_mode,
                "progress_detected": 1 if progress.get("progressed") else 0, "high_end_ai": 0, "cache_hit": 0,
                "status": "escalated", "error_type": "loop_guard" if progress.get("loop_detected") else err_type,
            },
            db=db,
        )
        return {
            **updated_task,
            "solver_action": step["action"],
            "progress": progress,
            "decision": step,
            "escalation": esc,
            "unblocks_count": unblocks_count,
            "downstream_task_ids": downstream_ids,
            "task": updated_task,
        }

    def action(self, task_id: int, action: str, data: dict[str, Any] | None) -> dict[str, Any]:
        eng = self.engine
        payload = data if isinstance(data, dict) else {}
        with eng.connect(True) as db:
            task = task_repo.get_task(db, task_id)
            status = task["status"]
            if action == "retry" and status in ("failed", "cancelled"):
                result = self._action_retry(db, task)
            elif action == "cancel" and status in ("queued", "running"):
                result = self._action_cancel(db, task_id)
            elif action == "pause" and status == "queued":
                result = self._action_pause(db, task, payload)
            elif action == "resume" and status in ("paused", "escalated"):
                result = self._action_resume(db, task, payload)
            elif action == "solve" and status in ("failed", "review"):
                result = self._action_solve(db, task, payload)
            elif action in ("approve", "reject") and status == "review":
                evidence = task_repo.field(payload, "evidence", 4000)
                if not evidence:
                    raise ValueError("请填写验收依据")
                result = eng.verification.apply_verdict(db, task_id, action, evidence)
            else:
                raise ValueError("当前任务状态不支持该操作")
        eng._bump_state_version()
        eng.wake.set()
        eng.scheduler.event.set()
        return result

    def import_plan(self, blueprint: dict[str, Any], supersede_previous: bool = True, close_open_requests: bool = True) -> dict[str, Any]:
        eng = self.engine
        with eng.connect(True) as db:
            res = planner_mod.import_blueprint(
                db, self._insert, blueprint, supersede_previous=supersede_previous, close_open_requests=close_open_requests,
            )
            solver_store.log_event(
                db, "[PLAN_IMPORT]",
                f"导入规划 {res['project']} {res['version']} ({res['level']})，创建 {len(res['created_ids'])} 项任务",
                level="info",
            )
        eng._bump_state_version()
        eng.wake.set()
        eng.scheduler.event.set()
        return res

    def list_plans(self, project: str | None = None, status: str | None = None, level: str | None = None) -> list[dict[str, Any]]:
        with self.engine.connect() as db:
            return planner_mod.list_plans(db, project=project, status=status, level=level)

    def list_plan_requests(self, status: str = "open", project: str | None = None) -> list[dict[str, Any]]:
        with self.engine.connect() as db:
            return planner_mod.list_plan_requests(db, status=status, project=project)

    def buffer_status(self, project: str | None = None, target: int = 10, low_watermark: int = 3) -> dict[str, Any]:
        with self.engine.connect() as db:
            return planner_mod.buffer_status(db, project=project, target=target, low_watermark=low_watermark)

    def replenish_plan(self, project: str, target: int = 10, low_watermark: int = 3, reason: str | None = None) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            status = planner_mod.buffer_status(db, project=project, target=target, low_watermark=low_watermark)
            req = planner_mod.ensure_planning_request(db, project, target=target, low_watermark=low_watermark, reason=reason)
            if req and req.get("created_new"):
                solver_store.log_event(
                    db, "[PLAN_REPLENISH]",
                    f"项目 {project} 触发滚动补料请求 #{req['id']}（就绪 {status['ready_count']}/{status['target']}）",
                    level="info",
                )
        return {"project": project, "buffer": status, "request": req, "needed": bool(status["needs_replenish"])}

    def list_escalations(self, status: str | None = None, project: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.engine.connect() as db:
            items = solver_escalation.list_escalations(db, status=status, project=project, limit=limit)
            for item in items:
                self.enrich_escalation_unblocks(db, item, persist=False)
            open_items = sorted(
                [x for x in items if x.get("status") == "open"],
                key=lambda x: (int(x.get("unblocks_count") or 0), x.get("updated") or "", int(x.get("id") or 0)),
                reverse=True,
            )
            other_items = sorted(
                [x for x in items if x.get("status") != "open"],
                key=lambda x: (x.get("updated") or "", int(x.get("id") or 0)),
                reverse=True,
            )
            return open_items + other_items

    def resolve_escalation(self, esc_id: int, resolution: str, status: str = "resolved", resume_tasks: bool = False) -> dict[str, Any]:
        eng = self.engine
        with eng.connect(True) as db:
            res = solver_escalation.resolve_escalation(db, esc_id, resolution, status=status)
            if resume_tasks and res.get("task_ids"):
                stamp = utc_now()
                for tid in res["task_ids"]:
                    db.execute("UPDATE tasks SET status='queued', updated=? WHERE id=? AND status='escalated'", (stamp, int(tid)))
            self.enrich_escalation_unblocks(db, res, persist=False)
            solver_store.log_event(
                db, "[RESOLVE]", f"升级工单 #{esc_id} 已处理（{res['status']}）：{str(resolution)[:160]}",
                level="info", task_id=(res["task_ids"][0] if res.get("task_ids") else None),
            )
        eng._bump_state_version()
        if resume_tasks:
            eng.wake.set()
            eng.scheduler.event.set()
        return res

    def recent_events(self, limit: int = 50, task_id: int | None = None, level: str | None = None, event_type: str | None = None) -> list[dict[str, Any]]:
        with self.engine.connect() as db:
            return solver_store.recent_events(db, limit=limit, task_id=task_id, level=level, event_type=event_type)

    def add_adr(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            row = self.engine.repo.add_adr(db, data)
            solver_store.log_event(db, "[ADR]", f"新增架构决策 #{row['id']}（{row['project']} {row['version']}）：{row['title']}", level="info")
            return row

    def list_adrs(self, project: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.engine.connect() as db:
            return self.engine.repo.list_adrs(db, project=project, limit=limit)
