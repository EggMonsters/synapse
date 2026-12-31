"""Tester-side offline alpha preview and checksummed ZIP export builders."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import uuid
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone

import synapse_core.solver.errors as solver
import synapse_core.telemetry.telemetry_core as telemetry
from synapse_core.common import (
    fetch_dicts as _fetch_dicts,
    parse_iso_ts as _parse_ts,
    table_exists as _table_exists,
    utc_now as now,
)
from synapse_core.telemetry.alpha_scrub import (
    ALL_CATEGORIES,
    CSV_FIELDS,
    FRAMEWORK_VERSION,
    PRIVACY_ATTESTATION,
    SCHEMA_VERSION,
    STRATEGY_VERSION,
    _hash_project,
    _parse_json_obj,
    _scrub_string,
    get_alpha_settings,
    hardware_profile,
    scrub_paths_and_pii,
)

def _normalize_categories(categories) -> tuple[str, ...]:
    if categories is None:
        return ALL_CATEGORIES
    if isinstance(categories, str):
        raw = [c.strip().lower() for c in categories.split(",") if c.strip()]
    elif isinstance(categories, (list, tuple, set, frozenset)):
        raw = [str(c).strip().lower() for c in categories if str(c).strip()]
    else:
        raise ValueError("categories 必须是列表或逗号分隔字符串")
    if not raw:
        raise ValueError("至少需要选择一个导出类别")
    unknown = [c for c in raw if c not in ALL_CATEGORIES]
    if unknown:
        raise ValueError(f"不支持的导出类别：{', '.join(unknown)}")
    selected_set = set(raw)
    return tuple(c for c in ALL_CATEGORIES if c in selected_set)


def _normalize_export_filters(project=None, days=None, experiment=None) -> dict:
    out = {}
    if isinstance(project, str) and project.strip() and project.strip().lower() != "all":
        out["project"] = project.strip()
    if days is not None and days != "":
        try:
            d = int(days)
        except (TypeError, ValueError) as exc:
            raise ValueError("days 必须是正整数") from exc
        if d <= 0:
            raise ValueError("days 必须是正整数")
        out["days"] = d
    if isinstance(experiment, str) and experiment.strip() and experiment.strip().lower() != "all":
        out["experiment"] = experiment.strip()
    return out


def _safe_manifest_filters(raw_filters: dict) -> dict:
    safe = {}
    if "project" in raw_filters:
        safe["project_hash"] = _hash_project(raw_filters["project"])
    if "days" in raw_filters:
        safe["days"] = raw_filters["days"]
    if "experiment" in raw_filters:
        safe["experiment"] = _scrub_string(raw_filters["experiment"], max_len=120)
    return safe


def _load_config_strategy_mode(db: sqlite3.Connection) -> str:
    if not _table_exists(db, "configuration"):
        return ""
    row = db.execute("SELECT data FROM configuration WHERE id=1").fetchone()
    if not row or not row[0]:
        return ""
    cfg = _parse_json_obj(row[0], {})
    val = cfg.get("strategy_mode")
    return _scrub_string(val, max_len=32) if isinstance(val, str) and val.strip() else ""


def _after_since(ts_str: str, since_dt: datetime | None) -> bool:
    if since_dt is None:
        return True
    dt = _parse_ts(ts_str)
    if dt is None:
        return False
    return dt > since_dt


def _within_cutoff(ts_str: str, cutoff_dt: datetime | None) -> bool:
    if cutoff_dt is None:
        return True
    dt = _parse_ts(ts_str)
    if dt is None:
        return False
    return dt >= cutoff_dt


def _worker_tier(worker_id, revision, provider_meta) -> str:
    return "local" if telemetry.is_local_worker(worker_id or "local", revision or "", provider_meta) else "remote"





def _export_task_records(
    all_tasks, *, cats, raw_filters, exp_task_ids, cutoff_dt, since_dt,
    provider_meta, default_strategy_mode, attempts_count_by_task, tel_by_task, track_ts,
):
    exported = []
    for t in all_tasks:
        if "project" in raw_filters and (t.get("project") or "") != raw_filters["project"]:
            continue
        if "experiment" in raw_filters and t.get("id") not in exp_task_ids:
            continue
        eff_ts = (t.get("updated") or t.get("created") or "").strip()
        rec_ts = (t.get("created") or t.get("updated") or "").strip()
        if not _within_cutoff(rec_ts or eff_ts, cutoff_dt):
            continue
        if not _after_since(eff_ts or rec_ts, since_dt):
            continue
        if "tasks" not in cats:
            continue

        wid = t.get("worker") or "local"
        rev = t.get("revision") or ""
        tier = _worker_tier(wid, rev, provider_meta)
        reason_info = telemetry.classify_reason(t.get("reason") or "")
        tel_ref = tel_by_task.get(t.get("id")) or {}
        jev_used = 1 if (reason_info["jev_used"] or tel_ref.get("jev_used") == 1) else 0
        jev_ms = reason_info["jev_ms"] if reason_info["jev_ms"] is not None else tel_ref.get("jev_ms")
        status = _scrub_string(t.get("status") or "", max_len=32)
        raw_err = t.get("error") or ""
        raw_out = t.get("output") or ""
        err_type = solver.classify_error(raw_err, raw_out) if (raw_err or status in ("failed", "escalated")) else ""
        att_cnt = max(int(t.get("attempt_no") or 1), int(attempts_count_by_task.get(t.get("id"), 0) or 1))

        exported.append({
            "record_type": "task",
            "original_id": int(t["id"]),
            "task_id": int(t["id"]),
            "parent_id": t.get("parent"),
            "project_hash": _hash_project(t.get("project")),
            "kind": _scrub_string(t.get("kind") or "", max_len=32),
            "effort": _scrub_string(t.get("effort") or "", max_len=16),
            "selected_effort": _scrub_string(t.get("selected") or "", max_len=16),
            "scheduling_mode": _scrub_string((t.get("mode") or "").strip().lower(), max_len=32),
            "strategy": _scrub_string(t.get("strategy") or "direct", max_len=64),
            "strategy_mode": _scrub_string(tel_ref.get("strategy_mode") or default_strategy_mode or "", max_len=32),
            "model": _scrub_string(t.get("model") or "", max_len=120),
            "revision": _scrub_string(rev, max_len=64),
            "worker_tier": tier,
            "experiment": _scrub_string(tel_ref.get("experiment") or raw_filters.get("experiment") or "", max_len=120),
            "status": status,
            "lab": 1 if t.get("lab") else 0,
            "scored": 1 if t.get("scored") else 0,
            "ms": max(0, int(t.get("ms") or 0)),
            "tokens": max(0, int(t.get("tokens") or 0)),
            "prompt_tokens": t.get("prompt_tokens"),
            "cached_tokens": t.get("cached_tokens"),
            "prompt_chars": len(t.get("prompt") or ""),
            "context_chars": len(t.get("context") or ""),
            "output_chars": len(raw_out),
            "jev_used": jev_used,
            "jev_fallback": 1 if reason_info["jev_fallback"] else 0,
            "jev_ms": int(jev_ms) if jev_ms is not None else None,
            "decision_cache_hit": 1 if (reason_info["decision_exact"] or reason_info["decision_sim"]) else 0,
            "cache_reordered": 1 if reason_info["cache_reorder"] else 0,
            "attempts": att_cnt,
            "cache_hit": 1 if t.get("cache_hit") else 0,
            "high_end_ai": 0 if tier == "local" else 1,
            "error_type": _scrub_string(err_type, max_len=64),
            "ts": rec_ts,
        })
        track_ts(eff_ts or rec_ts)
    return exported


def _export_attempt_records(
    all_attempts, *, tasks_by_id, raw_filters, exp_task_ids, cutoff_dt, since_dt,
    provider_meta, default_strategy_mode, tel_by_task, track_ts,
):
    exported = []
    for a in all_attempts:
        tid = a.get("task_id")
        parent_t = tasks_by_id.get(tid) if tid is not None else None
        if "project" in raw_filters and (not parent_t or (parent_t.get("project") or "") != raw_filters["project"]):
            continue
        if "experiment" in raw_filters and tid not in exp_task_ids:
            continue
        rec_ts = (a.get("created") or "").strip()
        if not _within_cutoff(rec_ts, cutoff_dt) or not _after_since(rec_ts, since_dt):
            continue

        wid = a.get("worker") or (parent_t.get("worker") if parent_t else "local") or "local"
        rev = a.get("revision") or (parent_t.get("revision") if parent_t else "") or ""
        tier = _worker_tier(wid, rev, provider_meta)
        tel_ref = tel_by_task.get(tid) or {}
        exported.append({
            "record_type": "attempt",
            "original_id": int(a["id"]),
            "task_id": tid,
            "parent_id": parent_t.get("parent") if parent_t else None,
            "project_hash": _hash_project(parent_t.get("project")) if parent_t else "",
            "kind": _scrub_string(parent_t.get("kind") or "", max_len=32) if parent_t else "",
            "scheduling_mode": _scrub_string((parent_t.get("mode") or "").strip().lower(), max_len=32) if parent_t else "",
            "strategy": _scrub_string(a.get("strategy") or "direct", max_len=64),
            "strategy_mode": _scrub_string(tel_ref.get("strategy_mode") or default_strategy_mode or "", max_len=32),
            "model": _scrub_string(a.get("model") or "", max_len=120),
            "revision": _scrub_string(rev, max_len=64),
            "worker_tier": tier,
            "experiment": _scrub_string(tel_ref.get("experiment") or raw_filters.get("experiment") or "", max_len=120),
            "status": _scrub_string(a.get("status") or "", max_len=32),
            "ms": a.get("ms"),
            "tokens": a.get("tokens"),
            "prompt_tokens": None,
            "cached_tokens": None,
            "prompt_chars": None,
            "context_chars": None,
            "output_chars": None,
            "jev_used": None,
            "jev_ms": None,
            "attempts": int(a.get("attempt_no") or 1),
            "checks_passed": a.get("checks_passed"),
            "checks_total": a.get("checks_total"),
            "tests_passed": a.get("tests_passed"),
            "tests_total": a.get("tests_total"),
            "cache_hit": 0,
            "high_end_ai": 0 if tier == "local" else 1,
            "error_type": _scrub_string(a.get("error_type") or "", max_len=64),
            "ts": rec_ts,
        })
        track_ts(rec_ts)
    return exported


def _export_telemetry_records(
    all_tel, *, tasks_by_id, raw_filters, cutoff_dt, since_dt, provider_meta, track_ts,
):
    exported = []
    for r in all_tel:
        if "project" in raw_filters and (r.get("project") or "") != raw_filters["project"]:
            continue
        if "experiment" in raw_filters and (r.get("experiment") or "") != raw_filters["experiment"]:
            continue
        rec_ts = (r.get("ts") or "").strip()
        if not _within_cutoff(rec_ts, cutoff_dt) or not _after_since(rec_ts, since_dt):
            continue

        safe_r = telemetry.sanitize_record(r)
        tid = safe_r.get("task_id")
        parent_t = tasks_by_id.get(tid) if tid is not None else None
        wid = safe_r.get("worker") or "local"
        rev = safe_r.get("revision") or ""
        tier = _worker_tier(wid, rev, provider_meta)
        in_tok, out_tok = safe_r.get("input_tokens"), safe_r.get("output_tokens")
        total_tok = (in_tok or 0) + (out_tok or 0) if (in_tok is not None or out_tok is not None) else None

        exported.append({
            "record_type": "telemetry",
            "original_id": int(r["id"]),
            "event_type": _scrub_string(safe_r.get("event_type") or "", max_len=64),
            "task_id": tid,
            "parent_id": safe_r.get("parent_id"),
            "project_hash": _hash_project(r.get("project")),
            "kind": _scrub_string(safe_r.get("kind") or "", max_len=32),
            "scheduling_mode": _scrub_string((parent_t.get("mode") or "").strip().lower(), max_len=32) if parent_t else "",
            "strategy": _scrub_string(safe_r.get("strategy") or "", max_len=64),
            "strategy_mode": _scrub_string(safe_r.get("strategy_mode") or "", max_len=32),
            "model": _scrub_string(safe_r.get("model") or "", max_len=120),
            "revision": _scrub_string(rev, max_len=64),
            "worker_tier": tier,
            "experiment": _scrub_string(safe_r.get("experiment") or "", max_len=120),
            "status": _scrub_string(safe_r.get("status") or "", max_len=32),
            "ms": safe_r.get("duration_ms"),
            "queue_wait_ms": safe_r.get("queue_wait_ms"),
            "tokens": total_tok,
            "prompt_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": safe_r.get("cached_tokens"),
            "prompt_chars": None,
            "context_chars": None,
            "output_chars": None,
            "jev_used": safe_r.get("jev_used"),
            "jev_ms": safe_r.get("jev_ms"),
            "attempts": safe_r.get("attempt_no"),
            "tests_passed": safe_r.get("tests_passed"),
            "tests_total": safe_r.get("tests_total"),
            "lines_changed": safe_r.get("lines_changed"),
            "progress_detected": safe_r.get("progress_detected"),
            "cache_hit": safe_r.get("cache_hit"),
            "high_end_ai": safe_r.get("high_end_ai"),
            "error_type": _scrub_string(safe_r.get("error_type") or "", max_len=64),
            "ts": rec_ts,
        })
        track_ts(rec_ts)
    return exported


def _export_experiment_records(all_exp, *, raw_filters, cutoff_dt, since_dt, track_ts):
    exported = []
    for e in all_exp:
        if "experiment" in raw_filters and (e.get("name") or "") != raw_filters["experiment"]:
            continue
        rec_ts = (e.get("created") or "").strip()
        if not _within_cutoff(rec_ts, cutoff_dt) or not _after_since(rec_ts, since_dt):
            continue
        raw_payload = _parse_json_obj(e.get("payload"), {})
        if "project" in raw_filters:
            exp_proj = raw_payload.get("project") if isinstance(raw_payload, dict) else ""
            if exp_proj and exp_proj != raw_filters["project"]:
                continue
        safe_payload = scrub_paths_and_pii(
            telemetry.sanitize_payload(raw_payload, strip_raw_text=True, max_str_len=400),
            strip_raw_fields=True,
            max_str_len=400,
        )
        if isinstance(safe_payload, dict) and "project" in safe_payload:
            safe_payload["project_hash"] = _hash_project(safe_payload.pop("project"))
        exported.append({
            "record_type": "experiment",
            "original_id": int(e["id"]),
            "task_id": None,
            "parent_id": None,
            "project_hash": _hash_project(raw_payload.get("project")) if isinstance(raw_payload, dict) else "",
            "kind": _scrub_string(e.get("kind") or "", max_len=64),
            "scheduling_mode": "",
            "strategy": "",
            "strategy_mode": "",
            "model": "",
            "worker_tier": "",
            "experiment": _scrub_string(e.get("name") or "", max_len=120),
            "summary": _scrub_string(e.get("summary") or "", max_len=240),
            "payload": safe_payload,
            "status": "recorded",
            "ms": None,
            "tokens": None,
            "prompt_tokens": None,
            "cached_tokens": None,
            "prompt_chars": None,
            "context_chars": None,
            "output_chars": None,
            "jev_used": None,
            "jev_ms": None,
            "attempts": None,
            "cache_hit": None,
            "high_end_ai": None,
            "error_type": "",
            "ts": rec_ts,
        })
        track_ts(rec_ts)
    return exported


def _export_escalation_records(all_esc, *, raw_filters, exp_task_ids, cutoff_dt, since_dt, track_ts):
    exported = []
    for esc in all_esc:
        if "project" in raw_filters and (esc.get("project") or "") != raw_filters["project"]:
            continue
        esc_task_ids = [
            int(x) for x in _parse_json_obj(esc.get("task_ids"), [])
            if isinstance(x, int) or str(x).isdigit()
        ]
        if "experiment" in raw_filters and not (set(esc_task_ids) & exp_task_ids):
            continue
        eff_ts = (esc.get("updated") or esc.get("created") or "").strip()
        rec_ts = (esc.get("created") or esc.get("updated") or "").strip()
        if not _within_cutoff(rec_ts or eff_ts, cutoff_dt) or not _after_since(eff_ts or rec_ts, since_dt):
            continue

        parsed_rep = _parse_json_obj(esc.get("report"), {})
        prob = parsed_rep.get("problem") if isinstance(parsed_rep, dict) and isinstance(parsed_rep.get("problem"), dict) else {}
        exported.append({
            "record_type": "escalation",
            "original_id": int(esc["id"]),
            "task_id": esc_task_ids[0] if esc_task_ids else None,
            "parent_id": None,
            "task_count": len(esc_task_ids),
            "project_hash": _hash_project(esc.get("project")),
            "fingerprint_hash": str(esc.get("fingerprint") or "")[:16],
            "kind": _scrub_string(prob.get("kind") or "", max_len=32),
            "scheduling_mode": "",
            "strategy": "",
            "strategy_mode": "",
            "model": "",
            "worker_tier": "remote",
            "experiment": _scrub_string(raw_filters.get("experiment") or "", max_len=120),
            "status": _scrub_string(esc.get("status") or "open", max_len=32),
            "unblocks_count": int(parsed_rep.get("unblocks_count") or 0) if isinstance(parsed_rep, dict) else 0,
            "ms": None,
            "tokens": None,
            "prompt_tokens": None,
            "cached_tokens": None,
            "prompt_chars": None,
            "context_chars": None,
            "output_chars": None,
            "jev_used": None,
            "jev_ms": None,
            "attempts": None,
            "cache_hit": None,
            "high_end_ai": 1,
            "error_type": _scrub_string(prob.get("error_type") or "", max_len=64),
            "ts": rec_ts,
        })
        track_ts(eff_ts or rec_ts)
    return exported


def _export_summary_section(db: sqlite3.Connection, cats, raw_filters: dict) -> dict:
    if "summary" not in cats:
        return {"included": False, "note": "summary category excluded by tester"}
    raw_summary = telemetry.compute_analytics(db, filters=raw_filters)
    if isinstance(raw_summary.get("filters"), dict) and "project" in raw_summary["filters"]:
        raw_summary["filters"] = dict(raw_summary["filters"])
        raw_summary["filters"]["project_hash"] = _hash_project(raw_summary["filters"].pop("project"))
    if isinstance(raw_summary.get("experiments"), list):
        clean_exps = []
        for item in raw_summary["experiments"]:
            item_copy = dict(item)
            if isinstance(item_copy.get("payload"), dict) and "project" in item_copy["payload"]:
                p_copy = dict(item_copy["payload"])
                p_copy["project_hash"] = _hash_project(p_copy.pop("project"))
                item_copy["payload"] = p_copy
            clean_exps.append(item_copy)
        raw_summary["experiments"] = clean_exps
    return scrub_paths_and_pii(raw_summary, strip_raw_fields=True, max_str_len=500)


def _build_export_bundle(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    hardware_profile_fn=None,
) -> dict:
    settings = get_alpha_settings(db)
    cats = _normalize_categories(categories)
    raw_filters = _normalize_export_filters(project=project, days=days, experiment=experiment)
    safe_filters = _safe_manifest_filters(raw_filters)

    cutoff_dt = (datetime.now(timezone.utc) - timedelta(days=raw_filters["days"])) if "days" in raw_filters else None
    since_ts = settings["last_export_ts"] if incremental else ""
    since_dt = _parse_ts(since_ts) if (incremental and since_ts) else None

    provider_meta = telemetry.load_provider_meta(db)
    default_strategy_mode = _load_config_strategy_mode(db)

    all_tasks = _fetch_dicts(db, "SELECT * FROM tasks ORDER BY id ASC") if _table_exists(db, "tasks") else []
    tasks_by_id = {t.get("id"): t for t in all_tasks}
    all_attempts = _fetch_dicts(db, "SELECT * FROM attempts ORDER BY id ASC") if _table_exists(db, "attempts") else []
    all_tel = _fetch_dicts(db, "SELECT * FROM telemetry_records ORDER BY id ASC") if _table_exists(db, "telemetry_records") else []
    all_exp = _fetch_dicts(db, "SELECT * FROM experiments ORDER BY id ASC") if _table_exists(db, "experiments") else []
    all_esc = _fetch_dicts(db, "SELECT * FROM escalations ORDER BY id ASC") if _table_exists(db, "escalations") else []

    attempts_count_by_task = Counter(a["task_id"] for a in all_attempts if a.get("task_id") is not None)
    tel_by_task = {}
    exp_task_ids = set()
    for r in all_tel:
        tid = r.get("task_id")
        if tid is not None:
            tel_by_task[tid] = r
            if "experiment" in raw_filters and (r.get("experiment") or "") == raw_filters["experiment"]:
                exp_task_ids.add(tid)

    max_exported = [None, ""]

    def _track_ts(ts_val: str):
        dt = _parse_ts(ts_val)
        if dt is not None and (max_exported[0] is None or dt > max_exported[0]):
            max_exported[0] = dt
            max_exported[1] = ts_val

    exported_tasks = _export_task_records(
        all_tasks, cats=cats, raw_filters=raw_filters, exp_task_ids=exp_task_ids,
        cutoff_dt=cutoff_dt, since_dt=since_dt, provider_meta=provider_meta,
        default_strategy_mode=default_strategy_mode, attempts_count_by_task=attempts_count_by_task,
        tel_by_task=tel_by_task, track_ts=_track_ts,
    )
    exported_attempts = (
        _export_attempt_records(
            all_attempts, tasks_by_id=tasks_by_id, raw_filters=raw_filters, exp_task_ids=exp_task_ids,
            cutoff_dt=cutoff_dt, since_dt=since_dt, provider_meta=provider_meta,
            default_strategy_mode=default_strategy_mode, tel_by_task=tel_by_task, track_ts=_track_ts,
        )
        if "attempts" in cats else []
    )
    exported_tel = (
        _export_telemetry_records(
            all_tel, tasks_by_id=tasks_by_id, raw_filters=raw_filters,
            cutoff_dt=cutoff_dt, since_dt=since_dt, provider_meta=provider_meta, track_ts=_track_ts,
        )
        if "telemetry" in cats else []
    )
    exported_exp = (
        _export_experiment_records(all_exp, raw_filters=raw_filters, cutoff_dt=cutoff_dt, since_dt=since_dt, track_ts=_track_ts)
        if "experiments" in cats else []
    )
    exported_esc = (
        _export_escalation_records(
            all_esc, raw_filters=raw_filters, exp_task_ids=exp_task_ids,
            cutoff_dt=cutoff_dt, since_dt=since_dt, track_ts=_track_ts,
        )
        if "escalations" in cats else []
    )

    all_records = exported_tasks + exported_attempts + exported_tel + exported_exp + exported_esc
    safe_summary = _export_summary_section(db, cats, raw_filters)
    hw_fn = hardware_profile_fn or hardware_profile
    return {
        "settings": settings,
        "categories": list(cats),
        "filters": safe_filters,
        "incremental": bool(incremental),
        "since_ts": since_ts,
        "hardware": scrub_paths_and_pii(hw_fn()),
        "counts": {
            "summary": 1 if "summary" in cats else 0,
            "tasks": len(exported_tasks),
            "attempts": len(exported_attempts),
            "telemetry": len(exported_tel),
            "experiments": len(exported_exp),
            "escalations": len(exported_esc),
            "total_records": len(all_records),
        },
        "summary": safe_summary,
        "records": all_records,
        "max_exported_ts": max_exported[1],
    }


def _render_records_csv(records: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, dialect="excel", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_FIELDS)
    for rec in records:
        row = []
        for col in CSV_FIELDS:
            val = rec.get(col)
            row.append("" if val is None else val)
        writer.writerow(row)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def preview_export(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    hardware_profile_fn=None,
) -> dict:
    """Preview sanitized export counts, first 3 sample records, size estimate, and hardware."""
    bundle = _build_export_bundle(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
        hardware_profile_fn=hardware_profile_fn,
    )
    summary_bytes = json.dumps(bundle["summary"], ensure_ascii=False).encode("utf-8")
    records_bytes = json.dumps(bundle["records"], ensure_ascii=False).encode("utf-8")
    csv_bytes = _render_records_csv(bundle["records"])
    estimated_bytes = len(summary_bytes) + len(records_bytes) + len(csv_bytes) + 1024

    return {
        "schema_version": SCHEMA_VERSION,
        "framework_version": FRAMEWORK_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "install_id": bundle["settings"]["install_id"],
        "tester_alias": bundle["settings"]["tester_alias"],
        "collection_enabled": bundle["settings"]["collection_enabled"],
        "hardware": bundle["hardware"],
        "categories": bundle["categories"],
        "filters": bundle["filters"],
        "incremental": bundle["incremental"],
        "since_ts": bundle["since_ts"],
        "counts": bundle["counts"],
        "sample_records": bundle["records"][:3],
        "estimated_bytes": estimated_bytes,
        "privacy_attestation": PRIVACY_ATTESTATION,
    }


def export_zip_package(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    mark_exported: bool = True,
    hardware_profile_fn=None,
) -> tuple[str, bytes, dict]:
    """Build a sanitized, checksummed offline ZIP package and optionally advance incremental watermark.

    Returns
    -------
    tuple[str, bytes, dict]
        (filename, zip_bytes, manifest)
    """
    bundle = _build_export_bundle(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
        hardware_profile_fn=hardware_profile_fn,
    )
    package_id = uuid.uuid4().hex
    created = now()
    install_id = bundle["settings"]["install_id"]

    summary_bytes = json.dumps(bundle["summary"], ensure_ascii=False, indent=2).encode("utf-8")
    records_payload = {
        "schema_version": SCHEMA_VERSION,
        "package_id": package_id,
        "install_id": install_id,
        "records": bundle["records"],
    }
    records_bytes = json.dumps(records_payload, ensure_ascii=False, indent=2).encode("utf-8")
    csv_bytes = _render_records_csv(bundle["records"])

    checksums = {
        "summary.json": hashlib.sha256(summary_bytes).hexdigest(),
        "records.json": hashlib.sha256(records_bytes).hexdigest(),
        "records.csv": hashlib.sha256(csv_bytes).hexdigest(),
    }

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "framework_version": FRAMEWORK_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "package_id": package_id,
        "install_id": install_id,
        "tester_alias": bundle["settings"]["tester_alias"],
        "created": created,
        "filters": bundle["filters"],
        "incremental": bundle["incremental"],
        "since_ts": bundle["since_ts"],
        "hardware": bundle["hardware"],
        "categories": bundle["categories"],
        "counts": bundle["counts"],
        "privacy_attestation": PRIVACY_ATTESTATION,
        "checksums": checksums,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest_bytes)
        zf.writestr("summary.json", summary_bytes)
        zf.writestr("records.json", records_bytes)
        zf.writestr("records.csv", csv_bytes)
    zip_bytes = buf.getvalue()

    if incremental and mark_exported:
        watermark = bundle["max_exported_ts"]
        if not watermark:
            watermark = bundle["since_ts"] or created
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('last_export_ts', ?)",
            (watermark,),
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"synapse-alpha-{install_id[:8]}-{stamp}.zip"
    return filename, zip_bytes, manifest


