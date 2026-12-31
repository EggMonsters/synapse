"""VerificationService: recovery, architecture invalidation, verdict recording, and test preflight."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import synapse_core.cache.artifact_cache as artifact_cache_mod
import synapse_core.solver.errors as solver_errors
import synapse_core.solver.store as solver_store
import synapse_core.storage.task_repository as task_repo
import synapse_core.verification.gates as gates_mod
from synapse_core.common import utc_now


class VerificationService:
    """Coordinates quality gates, task approval/rejection verdicts, recovery, and invalidation."""

    def __init__(self, db_manager: Any, base_dir: Path, *, artifact_cache_enabled_getter=None) -> None:
        self._db = db_manager
        self.base_dir = Path(base_dir)
        self._artifact_cache_enabled_getter = artifact_cache_enabled_getter or (lambda: True)

    def preflight_test_command(self, test_command: str) -> dict[str, Any]:
        return gates_mod.preflight_test_command(self.base_dir, test_command)

    def recover(
        self,
        *,
        prune_orphans: bool = False,
        worktrees_dir: Path | str | None = None,
        interrupted_action: str = "failed",
    ) -> dict[str, Any]:
        wt_dir = worktrees_dir if worktrees_dir is not None else (Path(self._db.path).resolve().parent / "worktrees")
        with self._db.connect(True) as db:
            res = gates_mod.recover_workspace(
                db,
                worktrees_dir=wt_dir,
                interrupted_action=interrupted_action,
                prune_orphans=bool(prune_orphans),
            )
            solver_store.log_event(db, "[RECOVERY]", res["summary"], level="info" if res["ok"] else "warn")
            return res

    def invalidate(
        self,
        changed_files: list[str],
        *,
        apply: bool = False,
        project: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        eff_reason = reason or gates_mod.INVALIDATION_REASON
        with self._db.connect(True) as db:
            res = gates_mod.analyze_invalidation(
                db,
                changed_files,
                apply=bool(apply),
                project=project,
                reason=eff_reason,
            )
            if apply and res["applied_ids"]:
                solver_store.log_event(
                    db,
                    "[INVALIDATE]",
                    f"架构变更影响 {len(res['applied_ids'])} 个任务（已暂停）：{res['applied_ids'][:10]}",
                    level="warn",
                )
            return res

    def apply_verdict(
        self,
        db: sqlite3.Connection,
        task_id: int,
        action: str,
        evidence: str,
    ) -> dict[str, Any]:
        """Apply an ``approve`` or ``reject`` verdict to a ``review`` task inside a write transaction."""
        target = "passed" if action == "approve" else "failed"
        db.execute(
            "UPDATE tasks SET status=?,evidence=?,scored=1,updated=? WHERE id=?",
            (target, evidence, utc_now(), task_id),
        )
        result = task_repo.get_task(db, task_id)
        root_id = task_repo.solver_chain_root_id(db, result)
        att_no = int(result.get("attempt_no") or 1)

        if action == "approve":
            if self._artifact_cache_enabled_getter() and not result.get("cache_hit"):
                artifact_cache_mod.store_artifact(db, result, base_dir=self.base_dir)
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
            had_prior_failure = att_no > 1 or result.get("parent") is not None or bool(prior_err)
            if had_prior_failure:
                if not prior_err and result.get("parent") is not None:
                    prow = db.execute(
                        "SELECT error, evidence, output FROM tasks WHERE id=?",
                        (int(result["parent"]),),
                    ).fetchone()
                    if prow and (prow["error"] or prow["evidence"]):
                        prior_err = solver_errors.classify_error(prow["error"] or prow["evidence"], prow["output"] or "")
                solver_store.record_experience(
                    db,
                    result,
                    result.get("strategy") or "direct",
                    succeeded=True,
                    note=evidence[:300],
                    error_type=prior_err or None,
                )
            solver_store.log_event(
                db,
                "[PASS]",
                f"任务 #{task_id} 验收通过：{evidence[:160]}",
                level="info",
                task_id=task_id,
                worker=result["worker"],
            )
        else:
            artifact_cache_mod.invalidate_artifact(db, result)
            rej_err_type = solver_errors.classify_error(evidence, result.get("output") or "")
            rej_err_hash = solver_errors.hash_error(evidence, rej_err_type)
            db.execute(
                """UPDATE attempts SET status='failed', error_type=?, error_hash=?, summary=?
                   WHERE id = (
                       SELECT id FROM attempts WHERE task_id=? AND attempt_no=? AND status='review'
                       ORDER BY id DESC LIMIT 1
                   )""",
                (rej_err_type, rej_err_hash, evidence[:240], root_id, att_no),
            )
            solver_store.log_event(
                db,
                "[REJECT]",
                f"任务 #{task_id} 验收驳回：{evidence[:160]}",
                level="warn",
                task_id=task_id,
                worker=result["worker"],
            )
        return result
