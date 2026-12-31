"""Eight-domain telemetry analytics calculators extracted from telemetry_core."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Callable

from synapse_core.common import parse_json_list, today_utc


def compute_overview_domain(
    *,
    tasks: list[dict[str, Any]],
    escalations: list[dict[str, Any]],
    tel_records: list[dict[str, Any]],
    exists: dict[str, bool],
    provider_meta: dict[str, dict[str, Any]],
    is_local_worker_fn: Callable[[str, str, dict[str, dict[str, Any]]], bool],
    is_fp_eligible_fn: Callable[[dict[str, Any]], bool],
    passed_first_try_fn: Callable[[dict[str, Any]], bool],
) -> tuple[dict[str, Any], int, int, int]:
    status_counts = Counter((t.get("status") or "unknown") for t in tasks)
    total_tasks = len(tasks)
    passed = status_counts["passed"]
    failed = status_counts["failed"]
    paused = status_counts["paused"]
    escalated_status = status_counts["escalated"]
    decided = passed + failed
    lab_tasks = sum(1 for t in tasks if bool(t.get("lab")))

    fp_roots = [t for t in tasks if is_fp_eligible_fn(t)]
    fp_decided = len(fp_roots)
    fp_passed = sum(1 for t in fp_roots if passed_first_try_fn(t))

    local_passed = 0
    total_local_runtime_ms = 0
    local_runtime_n = 0
    remote_worker_calls = 0
    remote_task_ids_counted: set[Any] = set()

    for t in tasks:
        wid = t.get("worker") or "local"
        rev = t.get("revision") or ""
        local = is_local_worker_fn(wid, rev, provider_meta)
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

    tel_high_end_extra = sum(
        1
        for r in tel_records
        if r.get("high_end_ai") == 1 and (r.get("task_id") is None or r.get("task_id") not in remote_task_ids_counted)
    )
    high_end_total = remote_worker_calls + escalation_total + tel_high_end_extra

    overview = {
        "n": total_tasks,
        "total_tasks": total_tasks,
        "lab_tasks": lab_tasks,
        "engineering_tasks": total_tasks - lab_tasks,
        "passed": passed,
        "failed": failed,
        "review": status_counts["review"],
        "queued": status_counts["queued"],
        "running": status_counts["running"],
        "paused": paused,
        "escalated": escalated_status,
        "escalated_paused": paused + escalated_status,
        "cancelled": status_counts["cancelled"],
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
    return overview, paused, open_escalations, resolved_escalations


def compute_models_domain(
    *,
    tasks: list[dict[str, Any]],
    tel_records: list[dict[str, Any]],
    provider_meta: dict[str, dict[str, Any]],
    is_local_worker_fn: Callable[[str, str, dict[str, dict[str, Any]]], bool],
    worker_ctx_fn: Callable[[str, str], int | None],
    is_fp_eligible_fn: Callable[[dict[str, Any]], bool],
    passed_first_try_fn: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    model_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for t in tasks:
        model_groups[(t.get("model") or "unknown", t.get("revision") or "", t.get("worker") or "local")].append(t)

    tel_input_by_task = {
        r["task_id"]: r["input_tokens"]
        for r in tel_records
        if r.get("task_id") is not None and r.get("input_tokens") is not None and r["input_tokens"] > 0
    }

    model_items = []
    for (m_name, m_rev, m_worker), group in model_groups.items():
        g_passed = sum(1 for t in group if t.get("status") == "passed")
        g_failed = sum(1 for t in group if t.get("status") == "failed")
        g_review = sum(1 for t in group if t.get("status") == "review")
        g_decided = g_passed + g_failed
        g_fp_roots = [t for t in group if is_fp_eligible_fn(t)]
        g_fp_n = len(g_fp_roots)
        g_fp_passed = sum(1 for t in g_fp_roots if passed_first_try_fn(t))

        lat_samples: list[int] = []
        tot_tokens = tps_tokens = tps_ms = tps_n = measured_n = 0
        ctx_win = worker_ctx_fn(m_worker, m_name)
        ctx_ratios: list[float] = []

        for t in group:
            if bool(t.get("cache_hit")):
                continue
            ms = int(t.get("ms") or 0)
            tok = int(t.get("tokens") or 0)
            if (t.get("status") or "") in ("passed", "failed", "review") or ms > 0 or tok > 0:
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

        model_items.append(
            {
                "model": m_name,
                "revision": m_rev,
                "worker": m_worker,
                "is_local": is_local_worker_fn(m_worker, m_rev, provider_meta),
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
            }
        )

    model_items.sort(key=lambda x: (-x["n"], x["model"], x["worker"]))
    return {"n": len(model_items), "total_samples": len(tasks), "items": model_items}


def compute_granularity_domain(
    *,
    tasks: list[dict[str, Any]],
    buckets_spec: tuple[tuple[str, int, int | None], ...],
    bucket_fn: Callable[[int], str],
    provider_meta: dict[str, dict[str, Any]],
    is_local_worker_fn: Callable[[str, str, dict[str, dict[str, Any]]], bool],
) -> dict[str, Any]:
    bucket_rows: dict[str, list[tuple[dict[str, Any], int]]] = {label: [] for label, _, _ in buckets_spec}
    for t in tasks:
        chars = len(t.get("prompt") or "") + len(t.get("context") or "")
        bucket_rows[bucket_fn(chars)].append((t, chars))

    granularity_buckets = []
    for label, lo, hi in buckets_spec:
        entries = bucket_rows[label]
        b_n = len(entries)
        b_passed = sum(1 for t, _ in entries if t.get("status") == "passed")
        b_failed = sum(1 for t, _ in entries if t.get("status") == "failed")
        b_dec = b_passed + b_failed
        b_ms = [int(t.get("ms") or 0) for t, _ in entries if not bool(t.get("cache_hit")) and int(t.get("ms") or 0) > 0]

        local_entries = [
            (t, c)
            for t, c in entries
            if is_local_worker_fn(t.get("worker") or "local", t.get("revision") or "", provider_meta)
        ]
        l_passed = sum(1 for t, _ in local_entries if t.get("status") == "passed")
        l_failed = sum(1 for t, _ in local_entries if t.get("status") == "failed")
        l_dec = l_passed + l_failed
        l_ms = [int(t.get("ms") or 0) for t, _ in local_entries if not bool(t.get("cache_hit")) and int(t.get("ms") or 0) > 0]

        granularity_buckets.append(
            {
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
            }
        )

    eligible = [b for b in granularity_buckets if b["local_decided_n"] >= 3 and b["local_pass_rate"] is not None]
    best_local = (
        max(eligible, key=lambda b: (b["local_pass_rate"], -(b["local_avg_ms"] or 10**9)))["bucket"]
        if eligible
        else None
    )
    return {"n": len(tasks), "buckets": granularity_buckets, "best_local_bucket": best_local}


def compute_planning_domain(
    *,
    tasks: list[dict[str, Any]],
    all_tasks_by_id: dict[Any, dict[str, Any]],
    plans: list[dict[str, Any]],
    plan_reqs: list[dict[str, Any]],
    exists: dict[str, bool],
    paused: int,
    split_depths_fn: Callable[[dict[Any, dict[str, Any]], list[dict[str, Any]]], dict[str, Any]],
) -> dict[str, Any]:
    ready_buffer = blocked_tasks = pre_analyzed_ready = invalidated_count = 0
    for t in tasks:
        if t.get("status") == "queued":
            deps = parse_json_list(t.get("depends_on"))
            if deps and not all((all_tasks_by_id.get(dep_id) or {}).get("status") == "passed" for dep_id in deps):
                blocked_tasks += 1
            else:
                ready_buffer += 1
            if t.get("planned"):
                pre_analyzed_ready += 1
        elif t.get("status") == "paused":
            reason_txt = (t.get("reason") or "") + " " + (t.get("error") or "")
            if any(kw in reason_txt.lower() for kw in ("架构", "基线", "变更", "失效", "invalidat")):
                invalidated_count += 1

    split_info = split_depths_fn(all_tasks_by_id, tasks)
    return {
        "n": len(tasks),
        "plans_available": exists["plans"],
        "plan_count": len(plans) if exists["plans"] else None,
        "active_plans": sum(1 for p in plans if (p.get("status") or "active") == "active") if exists["plans"] else None,
        "planned_tasks_total": sum(int(p.get("total_tasks") or 0) for p in plans) if exists["plans"] else None,
        "open_plan_requests": (
            sum(1 for pr in plan_reqs if (pr.get("status") or "open") == "open") if exists["plan_requests"] else None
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


def compute_scheduling_domain(
    *,
    tasks: list[dict[str, Any]],
    tel_records: list[dict[str, Any]],
    classify_reason_fn: Callable[[str], dict[str, Any]],
) -> tuple[dict[str, Any], int, int]:
    mode_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    jev_used_count = jev_fallback_count = cache_reorders = dec_exact_hits = dec_sim_hits = 0
    jev_latencies: list[int] = []
    jev_task_ids_measured: set[Any] = set()
    fallback_reasons: Counter[str] = Counter()

    for t in tasks:
        mode_groups[(t.get("mode") or "unknown").strip().lower()].append(t)
        parsed = classify_reason_fn(t.get("reason") or "")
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

    queue_waits: list[int] = []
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
        "n": len(tasks),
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
    return scheduling_jev, dec_exact_hits, dec_sim_hits


def compute_solver_domain(
    *,
    tasks: list[dict[str, Any]],
    all_tasks_by_id: dict[Any, dict[str, Any]],
    attempts: list[dict[str, Any]],
    escalations: list[dict[str, Any]],
    events: list[dict[str, Any]],
    tel_records: list[dict[str, Any]],
    exists: dict[str, bool],
    open_escalations: int,
    resolved_escalations: int,
) -> dict[str, Any]:
    attempts_avail = exists["attempts"]
    escalations_avail = exists["escalations"]
    total_tasks = len(tasks)

    loop_guard_triggers = None
    if attempts_avail or exists["events"] or exists["telemetry_records"]:
        lg_count = 0
        lg_event_tasks: set[Any] = set()
        for ev in events:
            if "loop" in (ev.get("event_type") or "").lower():
                lg_count += 1
                if ev.get("task_id") is not None:
                    lg_event_tasks.add(ev["task_id"])
        lg_attempt_tasks: set[Any] = set()
        for a in attempts:
            if (a.get("status") or "").lower() == "loop_guard" or (a.get("error_type") or "").lower() == "loop_guard":
                tid = a.get("task_id")
                if tid is None or tid not in lg_event_tasks:
                    lg_count += 1
                    if tid is not None:
                        lg_attempt_tasks.add(tid)
        lg_seen = lg_event_tasks | lg_attempt_tasks
        for r in tel_records:
            if (r.get("event_type") or "").lower() == "loop_guard" or (r.get("error_type") or "").lower() == "loop_guard":
                tid = r.get("task_id")
                if tid is None or tid not in lg_seen:
                    lg_count += 1
        loop_guard_triggers = lg_count

    error_breakdown: Counter[str] = Counter()
    by_strategy = []
    avg_attempts_per_solved = None
    solved_tasks_n = 0

    if attempts_avail:
        strat_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        attempts_by_tid: dict[Any, list[dict[str, Any]]] = defaultdict(list)
        for a in attempts:
            strat_groups[(a.get("strategy") or "unknown").strip()].append(a)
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
            by_strategy.append(
                {
                    "strategy": strat,
                    "n": len(s_rows),
                    "attempts": len(s_rows),
                    "succeeded": s_pass,
                    "failed": s_fail,
                    "decided_n": s_dec,
                    "success_rate": round(s_pass / s_dec, 4) if s_dec > 0 else None,
                    "avg_ms": round(sum(s_ms) / len(s_ms), 1) if s_ms else None,
                    "latency_n": len(s_ms),
                    "total_tokens": sum(max(0, int(a.get("tokens") or 0)) for a in s_rows),
                }
            )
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
        escalated_tids: set[Any] = set()
        filtered_tid_set = {t.get("id") for t in tasks}
        for e in escalations:
            for tid in parse_json_list(e.get("task_ids")):
                if not filtered_tid_set or tid in filtered_tid_set:
                    escalated_tids.add(tid)
        for t in tasks:
            if t.get("status") == "escalated" and t.get("id") is not None:
                escalated_tids.add(t["id"])
        if total_tasks > 0:
            esc_numerator = len(escalated_tids) if escalated_tids else len(escalations)
            escalation_rate = round(min(1.0, esc_numerator / total_tasks), 4)

    return {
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


def compute_caching_domain(
    *,
    tasks: list[dict[str, Any]],
    tel_records: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    exists: dict[str, bool],
    dec_exact_hits: int,
    dec_sim_hits: int,
) -> dict[str, Any]:
    kv_prompt = kv_cached = kv_n = kv_positive = 0
    kv_seen_tids: set[Any] = set()
    for t in tasks:
        if bool(t.get("cache_hit")):
            continue
        pt, ct = t.get("prompt_tokens"), t.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_prompt += pt
            kv_cached += ct
            kv_n += 1
            kv_positive += 1 if ct > 0 else 0
            if t.get("id") is not None:
                kv_seen_tids.add(t["id"])

    for r in tel_records:
        if r.get("cache_hit") == 1:
            continue
        tid = r.get("task_id")
        if tid is not None and tid in kv_seen_tids:
            continue
        pt, ct = r.get("input_tokens"), r.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_prompt += pt
            kv_cached += ct
            kv_n += 1
            kv_positive += 1 if ct > 0 else 0
            if tid is not None:
                kv_seen_tids.add(tid)

    total_tasks = len(tasks)
    art_task_hits = sum(1 for t in tasks if bool(t.get("cache_hit")) or "工程结果缓存" in (t.get("reason") or ""))
    dec_total_hits = dec_exact_hits + dec_sim_hits
    return {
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
            "stored_count": len(artifacts) if exists["artifact_cache"] else None,
            "table_hits_sum": sum(int(a.get("hits") or 0) for a in artifacts) if exists["artifact_cache"] else None,
            "n": total_tasks,
            "hit_rate": round(art_task_hits / total_tasks, 4) if total_tasks > 0 else None,
            "metric_type": "measured",
        },
    }


def compute_cost_budget_domain(
    *,
    tasks: list[dict[str, Any]],
    all_usage: list[dict[str, Any]],
    usage_period: list[dict[str, Any]],
    exists: dict[str, bool],
    provider_meta: dict[str, dict[str, Any]],
    is_local_worker_fn: Callable[[str, str, dict[str, dict[str, Any]]], bool],
) -> dict[str, Any]:
    local_tokens = remote_tokens = local_tasks_n = remote_tasks_n = 0
    for t in tasks:
        if bool(t.get("cache_hit")):
            continue
        tok = max(0, int(t.get("tokens") or 0))
        if is_local_worker_fn(t.get("worker") or "local", t.get("revision") or "", provider_meta):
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
        today_usage.append(
            {
                "worker": wid,
                "is_local": is_local_worker_fn(wid, "", provider_meta),
                "tokens": tok,
                "calls": calls,
                "daily_budget": budget,
                "budget_utilization": round(tok / budget, 4) if budget > 0 else None,
            }
        )
    today_usage.sort(key=lambda x: (-x["tokens"], x["worker"]))

    period_usage_by_worker: dict[str, dict[str, int]] = defaultdict(lambda: {"tokens": 0, "calls": 0})
    for u in usage_period:
        wid = u.get("worker") or "local"
        period_usage_by_worker[wid]["tokens"] += max(0, int(u.get("tokens") or 0))
        period_usage_by_worker[wid]["calls"] += max(0, int(u.get("calls") or 0))

    return {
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
                "is_local": is_local_worker_fn(wid, "", provider_meta),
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
