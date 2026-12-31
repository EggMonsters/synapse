"""EXP-004 read-only cache (R), prefix ordering (K), and classifier (J) pilots."""

from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import experiments.common.checkpoint as checkpoint_mod
import experiments.common.cost_tracker as cost_tracker_mod
import experiments.common.endpoints as endpoints_mod
import experiments.common.pricing as pricing_mod
import experiments.common.telemetry_hw as telemetry_hw
import synapse_core.cache.artifact_cache as artifact_cache
import synapse_core.cache.prefix as prefix_mod
import synapse_core.context.assembler as context_assembler
import synapse_core.context.prompt_builder as prompt_builder
import synapse_core.providers.adapter as adapter_mod
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.rules as rules_mod
from experiments.common.checkpoint import ResumeMismatchError, sha256_text, utc_now
from experiments.common.cost_tracker import BudgetExceededError, CostTracker, estimate_messages_max_prompt_tokens
from experiments.exp004.gate0 import (
    CHECKPOINT_SCHEMA_VERSION,
    K_FIXED_QUESTIONS,
    PILOT_R_PROBES,
    PROBLEMS_DIR,
    PROTOCOL_VERSION,
    _compute_probe_digest,
    _compute_problem_digest,
    _validate_problem_ids,
    _validate_resume_checkpoint,
    load_blocks_csv,
    load_tasks_csv,
)

def run_pilot_r(
    probe_ids: list[str] | None = None,
    *,
    worker_id: str | None = None,
    judge_id: str | None = None,
    dry_run: bool = True,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    data_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    shared_cost: CostTracker | None = None,
    _allow_shared_existing: bool = False,
    _cost_pre_restored: bool = False,
    _validate_only: bool = False,
    _hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """4-arm (R00/R01/R10/R11) read-only cache & invalidation pilot."""
    h = _hooks or {}
    resolve_ep = h.get("resolve_experiment_endpoints", endpoints_mod.resolve_experiment_endpoints)
    probe_engine = h.get("probe_local_engine_metadata", telemetry_hw.probe_local_engine_metadata)
    chat_fn = h.get("chat_fn", adapter_mod.chat)
    sleep_fn = h.get("sleep_fn", time.sleep)
    decision_fn = h.get("decision_fn", judge_mod.decision)
    pop_margin_fn = h.get("pop_decision_margin_fn", judge_mod.pop_decision_margin)
    jev_accept_fn = h.get("jev_accept_fn", judge_mod.jev_accept)
    rule_kind_fn = h.get("rule_kind_fn", rules_mod.rule_kind)
    git_sha_fn = h.get("git_head_sha", checkpoint_mod.git_head_sha)
    runner_sha_fn = h.get("runner_script_sha256", lambda: checkpoint_mod.runner_script_sha256(Path(__file__).resolve()))
    gpu_sampler = h.get("sample_gpu_telemetry", telemetry_hw.sample_gpu_telemetry)

    cp_file = Path(checkpoint_path) if checkpoint_path else None
    checkpoint_mod.guard_checkpoint_path(cp_file, "pilot_r", resume=resume, allow_shared_existing=_allow_shared_existing)

    provider = None
    judge_provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        provider, judge_provider, pricing, is_remote = resolve_ep(
            worker_id=worker_id,
            judge_id=judge_id,
            allow_remote=allow_remote,
            pricing_path=pricing_path,
            max_usd=max_usd,
            data_dir=data_dir,
        )
    cost = shared_cost if shared_cost is not None else CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)

    tasks_by_id = {t["id"]: t for t in load_tasks_csv() if t["id"].startswith("R")}
    sched_by_fam = {b["family"]: b for b in round1_family_schedule()}
    selected_probes = []
    seen_probe_ids: set[str] = set()
    for pid in (probe_ids or ["LOG", "FLOW"]):
        if pid in PILOT_R_PROBES:
            probe_obj = PILOT_R_PROBES[pid]
        elif pid in tasks_by_id:
            probe_obj = tasks_by_id[pid]
        else:
            raise ValueError(f"未知只读探针 ID: {pid}")
        if probe_obj["id"] in seen_probe_ids:
            raise ValueError(f"只读探针列表存在重复 ID: {probe_obj['id']}")
        seen_probe_ids.add(probe_obj["id"])
        selected_probes.append(probe_obj)

    r_max_tokens = 2048 if is_remote else 512
    planned_schedule: list[dict[str, Any]] = []
    planned_versions_by_probe: dict[str, list[str]] = {}
    expected_keys: list[tuple[str, str]] = []
    for p_idx, probe in enumerate(selected_probes):
        fam = probe.get("family", "")
        if fam in sched_by_fam:
            versions = tuple(sched_by_fam[fam]["R_versions"].split())
            arm_order = tuple(sched_by_fam[fam]["R_order"].split())
        else:
            versions = ("v0", "v0", "v1") if p_idx % 2 == 0 else ("v1", "v1", "v0")
            arm_order = ("R00", "R01", "R10", "R11") if p_idx % 2 == 0 else ("R11", "R10", "R01", "R00")
        planned_schedule.append({"probe_id": probe["id"], "versions": list(versions), "arms": list(arm_order)})
        planned_versions_by_probe[probe["id"]] = list(versions)
        for arm in arm_order:
            expected_keys.append((probe["id"], arm))

    checkpoint_meta = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "experiment": "EXP-004-R",
        "report_key": "pilot_r",
        "protocol_version": PROTOCOL_VERSION,
        "dry_run": bool(dry_run),
        "is_remote": bool(is_remote),
        "model": (provider or {}).get("model") if not dry_run else "dry-run",
        "model_revision": str((provider or {}).get("revision") or "") if not dry_run else "dry-run",
        "judge_model": (judge_provider or {}).get("model") if (judge_provider and not dry_run) else None,
        "arms": ["R00", "R01", "R10", "R11"],
        "items": [p["id"] for p in selected_probes],
        "item_digests": {p["id"]: _compute_probe_digest(p) for p in selected_probes},
        "schedule_digest": sha256_text(json.dumps(planned_schedule, sort_keys=True, ensure_ascii=False))[:24],
        "budget_config": {"r_max_tokens": r_max_tokens},
        "pricing": pricing_mod.build_pricing_fingerprint(pricing),
    }

    arms_results: list[dict[str, Any]] = []
    aborted_steps: list[dict[str, Any]] = []
    done_keys: set[tuple[str, str]] = set()
    resumed_from_existing = False
    prev_r: dict[str, Any] | None = None
    if resume and cp_file and cp_file.is_file():
        prev = json.loads(cp_file.read_text(encoding="utf-8"))
        prev_r = prev.get("pilot_r", prev) if isinstance(prev, dict) else {}
        _validate_resume_checkpoint(prev_r, checkpoint_meta, cp_file)
        resumed_from_existing = True
        prev_arms = list(prev_r.get("arms") or [])
        seen_resumed: set[tuple[str, str]] = set()
        expected_key_set = set(expected_keys)
        for a in prev_arms:
            key = (a.get("probe_id"), a.get("arm"))
            if key not in expected_key_set:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含当前排程之外的记录: {key}")
            if key in seen_resumed:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含重复记录: {key}")
            exp_vers = planned_versions_by_probe[a["probe_id"]]
            steps = a.get("steps") or []
            got_slots = [(s.get("step"), s.get("version")) for s in steps]
            exp_slots = [(idx + 1, v) for idx, v in enumerate(exp_vers)]
            if got_slots != exp_slots:
                raise ResumeMismatchError(
                    f"检查点 {cp_file} 中 {key} 步骤不完整或顺序不匹配（期望 {exp_slots}，实际 {got_slots}）"
                )
            seen_resumed.add(key)
            if not _cost_pre_restored:
                for s in steps:
                    if not s.get("artifact_hit") and not dry_run:
                        cost.restore_record(s, role="readonly_worker", require_usage=bool(is_remote))
        aborted_steps = list(prev_r.get("aborted_steps") or [])
        if not _cost_pre_restored:
            for s in aborted_steps:
                if not s.get("artifact_hit") and not dry_run:
                    cost.restore_record(s, role="readonly_worker", require_usage=bool(is_remote))
        arms_results = prev_arms
        done_keys = seen_resumed

    pending_r_keys = [k for k in expected_keys if k not in done_keys]
    if resumed_from_existing and not pending_r_keys:
        if _validate_only:
            return {}
        return copy.deepcopy(prev_r)

    current_engine_meta = probe_engine(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        checkpoint_mod.check_resume_engine_compat(prev_r.get("run_meta") if isinstance(prev_r, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = checkpoint_mod.resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_r,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(arms_results),
        pending_keys=pending_r_keys,
        extra_meta={"r_max_tokens": r_max_tokens},
        git_sha_fn=git_sha_fn,
        runner_sha_fn=runner_sha_fn,
        gpu_sampler=gpu_sampler,
    )

    halted = False
    halt_reason = ""
    stopped_by_budget = False

    def _build_r_payload() -> dict[str, Any]:
        counts = Counter((a["probe_id"], a["arm"]) for a in arms_results)
        dup_items = [list(k) for k, c in counts.items() if c > 1]
        missing_items = [list(k) for k in expected_keys if k not in counts]
        ok = (not halted) and (not stopped_by_budget) and (not dup_items) and (not missing_items)
        return {
            "experiment": "EXP-004-R",
            "protocol_version": PROTOCOL_VERSION,
            "checkpoint_meta": checkpoint_meta,
            "run_meta": run_meta,
            "resume_runs": resume_runs,
            "timestamp": base_timestamp if (resumed_from_existing and resume_record is None and base_timestamp) else utc_now(),
            "dry_run": dry_run,
            "model": checkpoint_meta["model"],
            "judge": (judge_provider or {}).get("url") if judge_provider else None,
            "ok": ok,
            "halted": halted,
            "halt_reason": halt_reason,
            "stopped_by_budget": stopped_by_budget,
            "missing_items": missing_items,
            "duplicate_items": dup_items,
            "cost": cost.to_dict(),
            "arms": arms_results,
            "aborted_steps": aborted_steps,
        }

    with tempfile.TemporaryDirectory(prefix="exp004_pilot_r_") as tmp:
        tmp_root = Path(tmp)
        for p_idx, probe in enumerate(selected_probes):
            versions = tuple(planned_schedule[p_idx]["versions"])
            arm_order = tuple(planned_schedule[p_idx]["arms"])
            for arm in arm_order:
                if (probe["id"], arm) in done_keys:
                    continue
                jev_on = arm[1] == "1"
                art_on = arm[2] == "1"
                arm_dir = tmp_root / f"{probe['id']}_{arm}"
                arm_dir.mkdir(parents=True, exist_ok=True)
                probe_file = arm_dir / "probe.py"
                db = sqlite3.connect(":memory:")
                artifact_cache.init(db)

                steps_log: list[dict[str, Any]] = []
                arm_aborted = False
                for step_idx, ver in enumerate(versions):
                    step_t0 = time.monotonic()
                    is_changed = step_idx == 2
                    src = (probe.get(ver) or "").strip() + "\n"
                    probe_file.write_text(src, encoding="utf-8")
                    ctx, _ = context_assembler.assemble_files(["probe.py"], base_dir=arm_dir)
                    norm_ctx = prefix_mod.normalize_context(ctx)
                    ctx_hash = prefix_mod.context_hash(norm_ctx)

                    jev_ms = 0
                    if dry_run:
                        classified = probe["kind"] if jev_on else rule_kind_fn(probe["prompt"])
                        cls_src = "jev_dry_run" if jev_on else "python_rules"
                    elif jev_on and judge_provider is not None:
                        t_j = time.monotonic()
                        try:
                            j_kind, j_conf, _ = decision_fn(probe["prompt"], 5, judge_provider)
                            j_margin = pop_margin_fn()
                            jev_ms = round((time.monotonic() - t_j) * 1000)
                            if jev_accept_fn(j_conf, j_margin):
                                classified = j_kind
                                cls_src = f"jev_sync({j_conf:.2f})" if j_conf is not None else "jev_sync"
                            else:
                                classified = rule_kind_fn(probe["prompt"])
                                cls_src = f"python_rules_low_conf({j_conf})"
                        except Exception as exc:
                            jev_ms = round((time.monotonic() - t_j) * 1000)
                            classified = rule_kind_fn(probe["prompt"])
                            cls_src = f"python_rules_fallback({type(exc).__name__})"
                    else:
                        classified = rule_kind_fn(probe["prompt"])
                        cls_src = "python_rules"

                    task_rec = {
                        "id": step_idx + 1,
                        "project": f"exp004_r_{probe['id']}_{arm}",
                        "kind": classified,
                        "prompt": probe["prompt"],
                        "checks": "",
                        "context": norm_ctx,
                        "context_hash": ctx_hash,
                        "read_files": json.dumps(["probe.py"]),
                        "model": (provider or {}).get("model") or "dry-run-model",
                        "revision": (provider or {}).get("revision") or "dry",
                        "no_cache": 0 if art_on else 1,
                        "lab": 0,
                        "parent": None,
                    }
                    hit = artifact_cache.lookup_artifact(db, task_rec, base_dir=arm_dir) if art_on else None
                    if hit is not None:
                        if is_changed:
                            halted = True
                            halt_reason = f"STALE_ARTIFACT_HIT: {probe['id']} arm={arm} ver={ver}"
                        cached_out = hit.get("output") or ""
                        wall_ms = round((time.monotonic() - step_t0) * 1000)
                        steps_log.append({
                            "step": step_idx + 1,
                            "version": ver,
                            "changed": is_changed,
                            "classified_kind": classified,
                            "cls_source": cls_src,
                            "jev_ms": jev_ms,
                            "artifact_hit": True,
                            "kv_applicable": False,
                            "prompt_tokens": None,
                            "cached_tokens": None,
                            "ms": 0,
                            "wall_ms": wall_ms,
                            "finish_reason": None,
                            "non_empty_output": bool(cached_out.strip()),
                            "usable_output": bool(cached_out.strip()),
                            "output": cached_out,
                        })
                        if halted:
                            break
                        continue

                    retry_events: list[dict[str, Any]] = []
                    finish_reason: str | None = None
                    if dry_run:
                        out_text = f"DRY_RUN_OUT_{probe['id']}_{ver}"
                        finish_reason = "dry_run"
                        usage = {"prompt_tokens": None, "cached_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None}
                        ms = 0
                        step_cost = {"peak_usd": None, "offpeak_usd": None}
                    else:
                        msgs = prompt_builder.compose_messages(task_rec, prompt_builder.GUIDES, layered=True)
                        est_pt = estimate_messages_max_prompt_tokens(msgs)
                        try:
                            t0 = time.monotonic()
                            resp, retry_events = cost_tracker_mod.chat_resilient_with_events(
                                provider, msgs, "low", r_max_tokens, int(provider.get("timeout") or 120),
                                temperature=0, is_remote=is_remote, cost_trackers=(cost,),
                                chat_fn=chat_fn, sleep_fn=sleep_fn,
                            )
                            ms = round((time.monotonic() - t0) * 1000)
                        except (RuntimeError, OSError) as exc:
                            stopped_by_budget = isinstance(exc, BudgetExceededError)
                            arm_aborted = True
                            halted = not stopped_by_budget
                            halt_reason = str(exc) or type(exc).__name__
                            for s in steps_log:
                                if not s.get("artifact_hit"):
                                    aborted_steps.append({"probe_id": probe["id"], "arm": arm, **s})
                            failed_evs = getattr(exc, "retry_events", None) or []
                            if failed_evs:
                                aborted_steps.append({
                                    "probe_id": probe["id"],
                                    "arm": arm,
                                    "artifact_hit": False,
                                    "failed_only": True,
                                    "retry_events": failed_evs,
                                })
                            break
                        out_text = (resp["choices"][0]["message"].get("content") or "").strip()
                        finish_reason = (resp["choices"][0].get("finish_reason") or "")
                        usage = extract_strict_usage(resp)
                        step_cost = cost.record(
                            usage, role="readonly_worker",
                            est_prompt_tokens=est_pt, max_output_tokens=r_max_tokens,
                        )

                    if art_on and out_text:
                        task_rec["output"] = out_text
                        artifact_cache.store_artifact(db, task_rec, base_dir=arm_dir)
                    wall_ms = round((time.monotonic() - step_t0) * 1000)
                    steps_log.append({
                        "step": step_idx + 1,
                        "version": ver,
                        "changed": is_changed,
                        "classified_kind": classified,
                        "cls_source": cls_src,
                        "jev_ms": jev_ms,
                        "artifact_hit": False,
                        "kv_applicable": not dry_run,
                        "ms": ms,
                        "wall_ms": wall_ms,
                        "finish_reason": finish_reason,
                        "non_empty_output": bool(out_text.strip()),
                        "usable_output": bool(out_text.strip()),
                        "output_preview": out_text[:240],
                        "retry_events": retry_events,
                        **usage,
                        **step_cost,
                    })

                db.close()
                if not arm_aborted:
                    arms_results.append({
                        "probe_id": probe["id"],
                        "arm": arm,
                        "jev": jev_on,
                        "artifact_cache": art_on,
                        "versions": list(versions),
                        "steps": steps_log,
                    })
                    done_keys.add((probe["id"], arm))
                    if resume_record is not None:
                        resume_record["added_keys"].append([probe["id"], arm])
                        resume_record["added_count"] = len(resume_record["added_keys"])
                    if not dry_run:
                        s_hits = [s["artifact_hit"] for s in steps_log]
                        print(
                            f"[EXP-004-R] {probe['id']} {arm} | kind={steps_log[0]['classified_kind']} "
                            f"hits={s_hits} | cum_peak=${cost.peak_usd:.4f}",
                            file=sys.stderr, flush=True,
                        )
                elif resume_record is not None:
                    resume_record["aborted_keys"].append([probe["id"], arm])
                if cp_file:
                    checkpoint_mod.update_checkpoint_section(cp_file, "pilot_r", _build_r_payload())
                if halted or stopped_by_budget:
                    break
            if halted or stopped_by_budget:
                break

    return _build_r_payload()


def compose_k_messages(
    *,
    prefix_mode: str,
    shared_material: str,
    question: str,
    system_role: str = "你是严谨的代码阅读助手。仅依据给定源码简短作答，不要编造。",
) -> list[dict[str, str]]:
    """Build P0 (question -> shared) or P1 (shared -> question) messages with identical blocks."""
    if prefix_mode not in ("P0", "P1"):
        raise ValueError(f"无效前缀模式: {prefix_mode}")
    sep = "\n\n---\n\n"
    if prefix_mode == "P0":
        user_content = f"问题：{question}{sep}{shared_material}"
    else:
        user_content = f"{shared_material}{sep}问题：{question}"
    return [
        {"role": "system", "content": system_role},
        {"role": "user", "content": user_content},
    ]


def extract_strict_usage(resp: dict[str, Any]) -> dict[str, int | None]:
    """Never coerce missing or invalid cached_tokens to 0."""
    usage = resp.get("usage") if isinstance(resp, dict) else None
    if not isinstance(usage, dict):
        return {
            "prompt_tokens": None,
            "cached_tokens": None,
            "completion_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
        }
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    tt = usage.get("total_tokens")
    raw_cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if raw_cached is None and "prompt_cache_hit_tokens" in usage:
        raw_cached = usage.get("prompt_cache_hit_tokens")
    raw_reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")

    pt_ok = pt if (type(pt) is int and pt > 0) else None
    ct_ok = ct if (type(ct) is int and ct >= 0) else None
    tt_ok = tt if (type(tt) is int and tt >= 0) else None
    cached_ok = (
        raw_cached
        if (type(raw_cached) is int and pt_ok is not None and 0 <= raw_cached <= pt_ok)
        else None
    )
    reasoning_ok = raw_reasoning if (type(raw_reasoning) is int and raw_reasoning >= 0) else None
    return {
        "prompt_tokens": pt_ok,
        "cached_tokens": cached_ok,
        "completion_tokens": ct_ok,
        "reasoning_tokens": reasoning_ok,
        "total_tokens": tt_ok,
    }


def summarize_k_stage(records: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [
        r for r in records
        if isinstance(r.get("prompt_tokens"), int) and r["prompt_tokens"] > 0
        and isinstance(r.get("cached_tokens"), int)
    ]
    pt_sum = sum(r["prompt_tokens"] for r in valid)
    ct_sum = sum(r["cached_tokens"] for r in valid)
    return {
        "total_calls": len(records),
        "valid_calls": len(valid),
        "missing_calls": len(records) - len(valid),
        "prompt_tokens": pt_sum if valid else None,
        "cached_tokens": ct_sum if valid else None,
        "hit_rate": round(ct_sum / pt_sum, 4) if (valid and pt_sum > 0) else None,
    }


def load_shared_material_for_problem(problem_id: str) -> tuple[str, str]:
    pdir = PROBLEMS_DIR / problem_id
    manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
    files = [m["file"] for m in manifest["modules"]]
    ctx, _ = context_assembler.assemble_files(files, base_dir=pdir / "starter", max_chars=24000)
    shared = (
        f"=== 公开接口契约 ({manifest['id']}) ===\n"
        f"{manifest['public_contract']}\n\n"
        f"=== 当前源码快照 ===\n{ctx}"
    )
    return shared, sha256_text(shared)[:16]



def round1_family_schedule() -> list[dict[str, str]]:
    """Return the exact preregistered Round 1 main schedule from blocks.csv."""
    rows = [b for b in load_blocks_csv() if b["stage"] == "main" and b["round"] == "1"]
    rows.sort(key=lambda b: int(b["position"]))
    return rows


_EXPECTED_K_SLOTS = (
    [("initial", i, qk) for i, (qk, _) in enumerate(K_FIXED_QUESTIONS)]
    + [("warm_replay", i, qk) for i, (qk, _) in enumerate(K_FIXED_QUESTIONS)]
)


def run_pilot_k(
    problem_ids: list[str],
    *,
    worker_id: str | None = None,
    dry_run: bool = True,
    reset_evidence: str = "none",
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    data_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    shared_cost: CostTracker | None = None,
    _allow_shared_existing: bool = False,
    _cost_pre_restored: bool = False,
    _validate_only: bool = False,
    _hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    h = _hooks or {}
    resolve_ep = h.get("resolve_experiment_endpoints", endpoints_mod.resolve_experiment_endpoints)
    probe_engine = h.get("probe_local_engine_metadata", telemetry_hw.probe_local_engine_metadata)
    chat_fn = h.get("chat_fn", adapter_mod.chat)
    sleep_fn = h.get("sleep_fn", time.sleep)
    git_sha_fn = h.get("git_head_sha", checkpoint_mod.git_head_sha)
    runner_sha_fn = h.get("runner_script_sha256", lambda: checkpoint_mod.runner_script_sha256(Path(__file__).resolve()))
    gpu_sampler = h.get("sample_gpu_telemetry", telemetry_hw.sample_gpu_telemetry)

    cp_file = Path(checkpoint_path) if checkpoint_path else None
    checkpoint_mod.guard_checkpoint_path(cp_file, "pilot_k", resume=resume, allow_shared_existing=_allow_shared_existing)
    validated_pids = _validate_problem_ids(problem_ids)
    provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        provider, _, pricing, is_remote = resolve_ep(
            worker_id=worker_id,
            allow_remote=allow_remote,
            pricing_path=pricing_path,
            max_usd=max_usd,
            data_dir=data_dir,
        )
    cost = shared_cost if shared_cost is not None else CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)

    sched_by_fam = {b["family"]: b for b in round1_family_schedule()}
    tasks_by_id = {t["id"]: t for t in load_tasks_csv()}
    k_cap = 256 if is_remote else 32

    planned_schedule: list[dict[str, Any]] = []
    expected_keys: list[tuple[str, str]] = []
    for pid in validated_pids:
        fam = (tasks_by_id.get(pid) or {}).get("family", "")
        k_order = tuple((sched_by_fam.get(fam) or {}).get("K_order", "P0 P1").split())
        if set(k_order) != {"P0", "P1"}:
            k_order = ("P0", "P1")
        planned_schedule.append({"problem": pid, "k_order": list(k_order)})
        for pm in k_order:
            expected_keys.append((pid, pm))

    checkpoint_meta = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "experiment": "EXP-004-K",
        "report_key": "pilot_k",
        "protocol_version": PROTOCOL_VERSION,
        "dry_run": bool(dry_run),
        "is_remote": bool(is_remote),
        "model": (provider or {}).get("model") if not dry_run else "dry-run",
        "model_revision": str((provider or {}).get("revision") or "") if not dry_run else "dry-run",
        "arms": ["P0", "P1"],
        "items": validated_pids,
        "item_digests": {pid: _compute_problem_digest(pid) for pid in validated_pids},
        "schedule_digest": sha256_text(json.dumps(planned_schedule, sort_keys=True, ensure_ascii=False))[:24],
        "budget_config": {"k_max_tokens": k_cap},
        "pricing": pricing_mod.build_pricing_fingerprint(pricing),
    }

    arms_out: list[dict[str, Any]] = []
    aborted_records: list[dict[str, Any]] = []
    done_keys: set[tuple[str, str]] = set()
    resumed_from_existing = False
    prev_k: dict[str, Any] | None = None
    if resume and cp_file and cp_file.is_file():
        prev = json.loads(cp_file.read_text(encoding="utf-8"))
        prev_k = prev.get("pilot_k", prev) if isinstance(prev, dict) else {}
        _validate_resume_checkpoint(prev_k, checkpoint_meta, cp_file)
        resumed_from_existing = True
        prev_arms = list(prev_k.get("arms") or [])
        seen_resumed: set[tuple[str, str]] = set()
        expected_key_set = set(expected_keys)
        for a in prev_arms:
            key = (a.get("problem"), a.get("prefix_mode"))
            if key not in expected_key_set:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含当前排程之外的记录: {key}")
            if key in seen_resumed:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含重复记录: {key}")
            recs = a.get("records") or []
            got_slots = [(rec.get("pass"), rec.get("q_idx"), rec.get("q_key")) for rec in recs]
            if got_slots != _EXPECTED_K_SLOTS:
                raise ResumeMismatchError(
                    f"检查点 {cp_file} 中 {key} 记录不完整或顺序不匹配（期望 8 条，实际 {len(recs)} 条）"
                )
            seen_resumed.add(key)
            for rec in recs:
                if bool(rec.get("dry_run")) != bool(dry_run):
                    raise ResumeMismatchError(f"检查点 {cp_file} 内部记录 dry_run 状态不一致: {key}")
                if not dry_run and not _cost_pre_restored:
                    cost.restore_record(rec, role="prefix_probe", require_usage=bool(is_remote))
        aborted_records = list(prev_k.get("aborted_records") or [])
        if not dry_run and not _cost_pre_restored:
            for rec in aborted_records:
                cost.restore_record(rec, role="prefix_probe", require_usage=bool(is_remote))
        arms_out = prev_arms
        done_keys = seen_resumed

    pending_k_keys = [k for k in expected_keys if k not in done_keys]
    if resumed_from_existing and not pending_k_keys:
        if _validate_only:
            return {}
        return copy.deepcopy(prev_k)

    current_engine_meta = probe_engine(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        checkpoint_mod.check_resume_engine_compat(prev_k.get("run_meta") if isinstance(prev_k, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = checkpoint_mod.resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_k,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(arms_out),
        pending_keys=pending_k_keys,
        extra_meta={"k_max_tokens": k_cap},
        git_sha_fn=git_sha_fn,
        runner_sha_fn=runner_sha_fn,
        gpu_sampler=gpu_sampler,
    )

    stopped_by_budget = False
    stop_reason = ""

    def _build_k_payload() -> dict[str, Any]:
        counts = Counter((a["problem"], a["prefix_mode"]) for a in arms_out)
        dup_items = [list(k) for k, c in counts.items() if c > 1]
        missing_items = [list(k) for k in expected_keys if k not in counts]
        ok = (not stop_reason) and (not dup_items) and (not missing_items)
        return {
            "experiment": "EXP-004-K",
            "protocol_version": PROTOCOL_VERSION,
            "checkpoint_meta": checkpoint_meta,
            "run_meta": run_meta,
            "resume_runs": resume_runs,
            "timestamp": base_timestamp if (resumed_from_existing and resume_record is None and base_timestamp) else utc_now(),
            "dry_run": dry_run,
            "model": checkpoint_meta["model"],
            "ok": ok,
            "stopped_by_budget": stopped_by_budget,
            "stop_reason": stop_reason,
            "missing_items": missing_items,
            "duplicate_items": dup_items,
            "cost": cost.to_dict(),
            "arms": arms_out,
            "aborted_records": aborted_records,
        }

    for p_idx, pid in enumerate(validated_pids):
        shared, snap_hash = load_shared_material_for_problem(pid)
        k_order = tuple(planned_schedule[p_idx]["k_order"])
        for prefix_mode in k_order:
            if (pid, prefix_mode) in done_keys:
                continue
            first_recs: list[dict[str, Any]] = []
            cross_recs: list[dict[str, Any]] = []
            warm_recs: list[dict[str, Any]] = []
            arm_aborted = False
            for pass_name, bucket_mode in (("initial", "split"), ("warm_replay", "warm")):
                for q_idx, (q_key, q_text) in enumerate(K_FIXED_QUESTIONS):
                    msgs = compose_k_messages(
                        prefix_mode=prefix_mode,
                        shared_material=shared,
                        question=q_text,
                    )
                    msg_hash = sha256_text(json.dumps(msgs, ensure_ascii=False))[:16]
                    if dry_run:
                        rec = {
                            "problem": pid,
                            "prefix_mode": prefix_mode,
                            "pass": pass_name,
                            "q_idx": q_idx,
                            "q_key": q_key,
                            "msg_hash": msg_hash,
                            "prompt_tokens": None,
                            "cached_tokens": None,
                            "completion_tokens": None,
                            "reasoning_tokens": None,
                            "ms": 0,
                            "dry_run": True,
                        }
                    else:
                        est_pt = estimate_messages_max_prompt_tokens(msgs)
                        try:
                            t0 = time.monotonic()
                            resp, retry_events = cost_tracker_mod.chat_resilient_with_events(
                                provider, msgs, "low", k_cap, int(provider.get("timeout") or 120),
                                temperature=0, is_remote=is_remote, cost_trackers=(cost,),
                                chat_fn=chat_fn, sleep_fn=sleep_fn,
                            )
                            ms = round((time.monotonic() - t0) * 1000)
                        except (RuntimeError, OSError) as exc:
                            stopped_by_budget = isinstance(exc, BudgetExceededError)
                            arm_aborted = True
                            stop_reason = str(exc) or type(exc).__name__
                            aborted_records.extend(first_recs + cross_recs + warm_recs)
                            failed_evs = getattr(exc, "retry_events", None) or []
                            if failed_evs:
                                aborted_records.append({
                                    "problem": pid,
                                    "prefix_mode": prefix_mode,
                                    "failed_only": True,
                                    "retry_events": failed_evs,
                                })
                            break
                        usage = extract_strict_usage(resp)
                        step_cost = cost.record(
                            usage, role="prefix_probe",
                            est_prompt_tokens=est_pt, max_output_tokens=k_cap,
                        )
                        rec = {
                            "problem": pid,
                            "prefix_mode": prefix_mode,
                            "pass": pass_name,
                            "q_idx": q_idx,
                            "q_key": q_key,
                            "msg_hash": msg_hash,
                            "ms": ms,
                            "dry_run": False,
                            "retry_events": retry_events,
                            **usage,
                            **step_cost,
                        }
                    if bucket_mode == "warm":
                        warm_recs.append(rec)
                    elif q_idx == 0:
                        first_recs.append(rec)
                    else:
                        cross_recs.append(rec)
                if arm_aborted:
                    break

            if not arm_aborted:
                first_cached = first_recs[0]["cached_tokens"] if first_recs else None
                if dry_run:
                    cold_status = "dry_run"
                elif is_remote:
                    cold_status = "natural" if first_cached is not None else "unknown"
                elif reset_evidence != "none" and first_cached == 0:
                    cold_status = "strict_cold"
                elif first_cached is None:
                    cold_status = "unknown"
                else:
                    cold_status = "natural"

                arm_entry = {
                    "problem": pid,
                    "snapshot_hash": snap_hash,
                    "prefix_mode": prefix_mode,
                    "reset_evidence": "remote_uncontrollable" if is_remote else reset_evidence,
                    "cold_status": cold_status,
                    "first_call": summarize_k_stage(first_recs),
                    "cross_task": summarize_k_stage(cross_recs),
                    "warm_replay": summarize_k_stage(warm_recs),
                    "records": first_recs + cross_recs + warm_recs,
                }
                arms_out.append(arm_entry)
                done_keys.add((pid, prefix_mode))
                if resume_record is not None:
                    resume_record["added_keys"].append([pid, prefix_mode])
                    resume_record["added_count"] = len(resume_record["added_keys"])
                if not dry_run:
                    print(
                        f"[EXP-004-K] {pid} {prefix_mode} | cross={arm_entry['cross_task']['hit_rate']} "
                        f"warm={arm_entry['warm_replay']['hit_rate']} | cum_peak=${cost.peak_usd:.4f}",
                        file=sys.stderr, flush=True,
                    )
            elif resume_record is not None:
                resume_record["aborted_keys"].append([pid, prefix_mode])
            if cp_file:
                checkpoint_mod.update_checkpoint_section(cp_file, "pilot_k", _build_k_payload())
            if arm_aborted:
                break
        if stop_reason:
            break

    return _build_k_payload()


def run_pilot_j_classify(
    *,
    judge_id: str = "jev",
    dry_run: bool = False,
    data_dir: str | Path | None = None,
    _hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-cloud-cost classification benchmark across all 50 tasks.csv prompts."""
    h = _hooks or {}
    resolve_ep = h.get("resolve_experiment_endpoints", endpoints_mod.resolve_experiment_endpoints)
    decision_fn = h.get("decision_fn", judge_mod.decision)
    pop_margin_fn = h.get("pop_decision_margin_fn", judge_mod.pop_decision_margin)
    jev_accept_fn = h.get("jev_accept_fn", judge_mod.jev_accept)
    rule_kind_fn = h.get("rule_kind_fn", rules_mod.rule_kind)

    judge_provider = None
    if not dry_run:
        _, judge_provider, _, _ = resolve_ep(
            judge_id=judge_id,
            data_dir=data_dir,
            require_worker=False,
        )

    tasks = load_tasks_csv()
    labels = ("plan", "code", "fix", "review", "docs")

    def _eval_stream(use_jev: bool) -> dict[str, Any]:
        confusion = {g: {p: 0 for p in labels} for g in labels}
        per_kind = {k: {"correct": 0, "total": 0} for k in labels}
        per_cue = {"explicit": {"correct": 0, "total": 0}, "implicit": {"correct": 0, "total": 0}}
        adopted = 0
        fallbacks = 0
        timeouts = 0
        total_ms = 0
        rows = []

        for t in tasks:
            gold = t["kind"]
            cue = t["cue"]
            prompt = t["prompt"]
            t0 = time.monotonic()
            raw_pred = None
            conf = None
            margin = None
            source = "python_rules"
            if use_jev and not dry_run and judge_provider is not None:
                try:
                    j_kind, j_conf, _ = decision_fn(prompt, 5, judge_provider)
                    j_margin = pop_margin_fn()
                    raw_pred, conf, margin = j_kind, j_conf, j_margin
                    if jev_accept_fn(j_conf, j_margin):
                        pred = j_kind
                        adopted += 1
                        source = "jev_sync"
                    else:
                        pred = rule_kind_fn(prompt)
                        fallbacks += 1
                        source = "fallback_low_conf"
                except Exception as exc:
                    pred = rule_kind_fn(prompt)
                    fallbacks += 1
                    if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                        timeouts += 1
                    source = f"fallback_{type(exc).__name__}"
            elif use_jev and dry_run:
                pred = rule_kind_fn(prompt)
                source = "jev_dry_run"
            else:
                pred = rule_kind_fn(prompt)
            ms = round((time.monotonic() - t0) * 1000)
            total_ms += ms

            confusion[gold][pred] += 1
            per_kind[gold]["total"] += 1
            per_cue[cue]["total"] += 1
            ok = pred == gold
            if ok:
                per_kind[gold]["correct"] += 1
                per_cue[cue]["correct"] += 1
            rows.append({
                "id": t["id"], "gold": gold, "cue": cue, "pred": pred,
                "raw_jev": raw_pred, "conf": conf, "margin": margin,
                "correct": ok, "source": source, "ms": ms,
            })

        f1s = []
        for lbl in labels:
            tp = confusion[lbl][lbl]
            fp = sum(confusion[g][lbl] for g in labels if g != lbl)
            fn = sum(confusion[lbl][p] for p in labels if p != lbl)
            prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
            rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
            f1s.append((2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0)
        correct_total = sum(1 for r in rows if r["correct"])
        raw_summary = None
        if use_jev and any(r["raw_jev"] is not None for r in rows):
            raw_conf = {g: {p: 0 for p in labels} for g in labels}
            raw_pk = {k: {"correct": 0, "total": 0} for k in labels}
            raw_pc = {"explicit": {"correct": 0, "total": 0}, "implicit": {"correct": 0, "total": 0}}
            for r in rows:
                g = r["gold"]
                rp = r["raw_jev"]
                raw_pk[g]["total"] += 1
                raw_pc[r["cue"]]["total"] += 1
                if rp in labels:
                    raw_conf[g][rp] += 1
                    if rp == g:
                        raw_pk[g]["correct"] += 1
                        raw_pc[r["cue"]]["correct"] += 1
            raw_f1s = []
            for lbl in labels:
                tp = raw_conf[lbl][lbl]
                fp = sum(raw_conf[g][lbl] for g in labels if g != lbl)
                fn = sum(raw_conf[lbl][p] for p in labels if p != lbl)
                prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
                rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
                raw_f1s.append((2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0)
            raw_correct = sum(v["correct"] for v in raw_pk.values())
            raw_summary = {
                "total": len(rows),
                "correct": raw_correct,
                "accuracy": round(raw_correct / len(rows), 4) if rows else 0.0,
                "macro_f1": round(sum(raw_f1s) / len(raw_f1s), 4),
                "per_kind": raw_pk,
                "per_cue": raw_pc,
                "confusion": raw_conf,
            }
        return {
            "total": len(rows),
            "correct": correct_total,
            "accuracy": round(correct_total / len(rows), 4) if rows else 0.0,
            "macro_f1": round(sum(f1s) / len(f1s), 4),
            "per_kind": per_kind,
            "per_cue": per_cue,
            "raw_jev_summary": raw_summary,
            "adopted": adopted,
            "fallbacks": fallbacks,
            "timeouts": timeouts,
            "total_ms": total_ms,
            "avg_ms": round(total_ms / len(rows), 2) if rows else 0.0,
            "confusion": confusion,
            "rows": rows,
        }

    return {
        "experiment": "EXP-004-J-CLASSIFY",
        "protocol_version": PROTOCOL_VERSION,
        "timestamp": utc_now(),
        "dry_run": dry_run,
        "ok": True,
        "judge_url": (judge_provider or {}).get("url"),
        "rules": _eval_stream(use_jev=False),
        "jev_sync": _eval_stream(use_jev=True),
    }


