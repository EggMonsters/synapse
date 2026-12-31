"""Offline Alpha Testing Telemetry Exporter & Researcher Mode Analysis Store."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import subprocess
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import synapse_core.telemetry.alpha_export as _export
import synapse_core.telemetry.alpha_scrub as _scrub
from synapse_core.common import fetch_dicts as _fetch_dicts, utc_now as now
from synapse_core.telemetry.alpha_scrub import (
    ALL_CATEGORIES,
    CSV_FIELDS,
    FRAMEWORK_VERSION,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    PRIVACY_ATTESTATION,
    SCHEMA_VERSION,
    STRATEGY_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    _READ_CHUNK_SIZE,
    _parse_json_obj,
    _scrub_string,
    delete_collected_data,
    get_alpha_settings,
    init_alpha,
    scrub_paths_and_pii,
    set_alpha_settings,
)


def hardware_profile() -> dict:
    return _scrub.hardware_profile(run_fn=subprocess.run)


def preview_export(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
) -> dict:
    return _export.preview_export(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
        hardware_profile_fn=hardware_profile,
    )


def export_zip_package(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    mark_exported: bool = True,
) -> tuple[str, bytes, dict]:
    return _export.export_zip_package(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
        mark_exported=mark_exported,
        hardware_profile_fn=hardware_profile,
    )



def _kv_totals(rows):
    kv_p = kv_c = kv_n = 0
    for r in rows:
        if bool(r.get("cache_hit")):
            continue
        pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_p += pt
            kv_c += ct
            kv_n += 1
    return kv_p, kv_c, kv_n


def _analyze_overview(exec_rows, tel_rows, fallback_exec_rows, esc_rows) -> dict:
    total_tasks = len(exec_rows)
    passed = sum(1 for r in exec_rows if (r.get("status") or "") == "passed")
    failed = sum(1 for r in exec_rows if (r.get("status") or "") == "failed")
    review = sum(1 for r in exec_rows if (r.get("status") or "") == "review")
    escalated = sum(1 for r in exec_rows if (r.get("status") or "") == "escalated")
    decided = passed + failed

    fp_eligible = [r for r in exec_rows if (r.get("status") or "") in ("passed", "failed")]
    fp_passed = sum(
        1 for r in fp_eligible
        if (r.get("status") or "") == "passed" and (r.get("attempts") is None or int(r["attempts"]) <= 1)
    )
    local_passed = sum(
        1 for r in exec_rows
        if (r.get("status") or "") == "passed" and (r.get("worker_tier") or "local") == "local"
    )

    lat_samples = []
    total_tokens = tps_tokens = tps_ms = tps_n = 0
    kv_prompt = kv_cached = kv_n = art_hits = remote_calls = 0
    remote_task_keys = set()
    kv_seen_keys = set()

    for r in exec_rows:
        if bool(r.get("cache_hit")):
            art_hits += 1
            continue
        ms, tok = int(r.get("ms") or 0), int(r.get("tokens") or 0)
        if ms > 0:
            lat_samples.append(ms)
        if tok > 0:
            total_tokens += tok
        if ms > 0 and tok > 0:
            tps_tokens += tok
            tps_ms += ms
            tps_n += 1
        pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
        if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
            kv_prompt += pt
            kv_cached += ct
            kv_n += 1
            if r.get("task_id") is not None:
                kv_seen_keys.add((r["install_id"], r["task_id"]))
        if (r.get("worker_tier") or "local") != "local" or r.get("high_end_ai") == 1:
            remote_calls += 1
            if r.get("task_id") is not None:
                remote_task_keys.add((r["install_id"], r["task_id"]))

    tel_high_end_extra = 0
    for r in tel_rows:
        key = (r["install_id"], r["task_id"]) if r.get("task_id") is not None else None
        if not bool(r.get("cache_hit")) and (key is None or key not in kv_seen_keys):
            pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
            if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                kv_prompt += pt
                kv_cached += ct
                kv_n += 1
                if key is not None:
                    kv_seen_keys.add(key)
        if r.get("high_end_ai") == 1 and (key is None or key not in remote_task_keys) and r not in fallback_exec_rows:
            tel_high_end_extra += 1

    esc_count = len(esc_rows)
    high_end_total = remote_calls + esc_count + tel_high_end_extra
    if high_end_total > 0:
        hie_value, hie_note = round(passed / high_end_total, 2), None
    elif passed > 0:
        hie_value, hie_note = None, "高端 AI 调用为 0（本机完全独立完成），不进行除零估算"
    else:
        hie_value, hie_note = None, "暂无已通过任务样本"

    return {
        "total_tasks": total_tasks,
        "passed": passed,
        "failed": failed,
        "review": review,
        "escalated": escalated,
        "decided": decided,
        "pass_rate": round(passed / decided, 4) if decided > 0 else None,
        "first_pass_rate": round(fp_passed / len(fp_eligible), 4) if fp_eligible else None,
        "first_pass_n": len(fp_eligible),
        "local_independent_rate": round(local_passed / passed, 4) if passed > 0 else None,
        "avg_ms": round(sum(lat_samples) / len(lat_samples), 1) if lat_samples else None,
        "latency_n": len(lat_samples),
        "total_tokens": total_tokens,
        "avg_tokens_per_sec": round(tps_tokens / (tps_ms / 1000.0), 2) if tps_n > 0 and tps_ms > 0 else None,
        "throughput_n": tps_n,
        "kv_cache": {
            "n": kv_n,
            "prompt_tokens": kv_prompt,
            "cached_tokens": kv_cached,
            "hit_rate": round(kv_cached / kv_prompt, 4) if kv_prompt > 0 else None,
            "status": "measured" if kv_n > 0 else "unavailable",
        },
        "artifact_cache": {
            "hits": art_hits,
            "n": total_tasks,
            "hit_rate": round(art_hits / total_tasks, 4) if total_tasks > 0 else None,
        },
        "high_end_ai_calls": {
            "total": high_end_total,
            "remote_worker_calls": remote_calls,
            "escalations": esc_count,
            "telemetry_flagged_calls": tel_high_end_extra,
            "metric_type": "proxy",
        },
        "hie_proxy": {
            "value": hie_value,
            "passed_tasks": passed,
            "high_end_ai_calls": high_end_total,
            "metric_type": "proxy",
            "formula": "passed_tasks / high_end_ai_calls",
            "note": hie_note,
        },
    }


def _analyze_by_scheduling_mode(exec_rows) -> dict:
    mode_groups = defaultdict(list)
    for r in exec_rows:
        mode_groups[(r.get("scheduling_mode") or "unknown").strip().lower() or "unknown"].append(r)

    mode_keys = ["rules", "sync", "async", "adaptive"]
    for extra_k in sorted(mode_groups):
        if extra_k not in mode_keys and extra_k != "unknown":
            mode_keys.append(extra_k)
    if "unknown" in mode_groups:
        mode_keys.append("unknown")

    out = {}
    for mk in mode_keys:
        grp = mode_groups.get(mk, [])
        mp = sum(1 for r in grp if r.get("status") == "passed")
        mf = sum(1 for r in grp if r.get("status") == "failed")
        md = mp + mf
        m_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        m_jev_ms = [int(r["jev_ms"]) for r in grp if r.get("jev_ms") is not None and int(r["jev_ms"]) >= 0]
        m_kv_p, m_kv_c, m_kv_n = _kv_totals(grp)
        m_he = sum(
            1 for r in grp
            if not bool(r.get("cache_hit")) and ((r.get("worker_tier") or "local") != "local" or r.get("high_end_ai") == 1)
        )
        out[mk] = {
            "n": len(grp),
            "passed": mp,
            "failed": mf,
            "decided_n": md,
            "pass_rate": round(mp / md, 4) if md > 0 else None,
            "avg_ms": round(sum(m_ms) / len(m_ms), 1) if m_ms else None,
            "latency_n": len(m_ms),
            "jev_used_count": sum(1 for r in grp if r.get("jev_used") == 1),
            "jev_avg_ms": round(sum(m_jev_ms) / len(m_jev_ms), 1) if m_jev_ms else None,
            "jev_latency_n": len(m_jev_ms),
            "kv_cache_hit_rate": round(m_kv_c / m_kv_p, 4) if m_kv_p > 0 else None,
            "kv_cache_n": m_kv_n,
            "high_end_ai_calls": m_he,
        }
    return out


def _analyze_by_model(exec_rows) -> list[dict]:
    groups = defaultdict(list)
    for r in exec_rows:
        groups[(r.get("model") or "unknown", r.get("worker_tier") or "local")].append(r)
    out = []
    for (mname, tier), grp in groups.items():
        mp = sum(1 for r in grp if r.get("status") == "passed")
        mf = sum(1 for r in grp if r.get("status") == "failed")
        md = mp + mf
        m_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        m_tok = sum(max(0, int(r.get("tokens") or 0)) for r in grp if not bool(r.get("cache_hit")))
        mt_tok = sum(int(r["tokens"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
        mt_ms = sum(int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
        kv_p, kv_c, kv_cnt = _kv_totals(grp)
        out.append({
            "model": mname,
            "worker_tier": tier,
            "n": len(grp),
            "passed": mp,
            "failed": mf,
            "decided_n": md,
            "pass_rate": round(mp / md, 4) if md > 0 else None,
            "avg_ms": round(sum(m_ms) / len(m_ms), 1) if m_ms else None,
            "total_tokens": m_tok,
            "avg_tokens_per_sec": round(mt_tok / (mt_ms / 1000.0), 2) if mt_ms > 0 else None,
            "kv_cache_hit_rate": round(kv_c / kv_p, 4) if kv_p > 0 else None,
            "kv_cache_n": kv_cnt,
        })
    out.sort(key=lambda x: (-x["n"], x["model"]))
    return out


def _analyze_by_hardware(exec_rows) -> list[dict]:
    groups = defaultdict(list)
    for r in exec_rows:
        groups[r.get("hardware_gpu") or "none"].append(r)
    out = []
    for gpu, grp in groups.items():
        hp = sum(1 for r in grp if r.get("status") == "passed")
        hf = sum(1 for r in grp if r.get("status") == "failed")
        hd = hp + hf
        h_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        ht_tok = sum(int(r["tokens"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
        ht_ms = sum(int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
        kv_p, kv_c, kv_cnt = _kv_totals(grp)
        out.append({
            "hardware_gpu": gpu,
            "testers_n": len({r["install_id"] for r in grp if r.get("install_id")}),
            "n": len(grp),
            "passed": hp,
            "failed": hf,
            "decided_n": hd,
            "pass_rate": round(hp / hd, 4) if hd > 0 else None,
            "avg_ms": round(sum(h_ms) / len(h_ms), 1) if h_ms else None,
            "avg_tokens_per_sec": round(ht_tok / (ht_ms / 1000.0), 2) if ht_ms > 0 else None,
            "kv_cache_hit_rate": round(kv_c / kv_p, 4) if kv_p > 0 else None,
            "kv_cache_n": kv_cnt,
        })
    out.sort(key=lambda x: (-x["n"], x["hardware_gpu"]))
    return out


def _analyze_by_kind(exec_rows) -> list[dict]:
    groups = defaultdict(list)
    for r in exec_rows:
        groups[r.get("kind") or "unknown"].append(r)
    out = []
    for kname, grp in groups.items():
        kp = sum(1 for r in grp if r.get("status") == "passed")
        kf = sum(1 for r in grp if r.get("status") == "failed")
        kd = kp + kf
        k_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        out.append({
            "kind": kname,
            "n": len(grp),
            "passed": kp,
            "failed": kf,
            "decided_n": kd,
            "pass_rate": round(kp / kd, 4) if kd > 0 else None,
            "avg_ms": round(sum(k_ms) / len(k_ms), 1) if k_ms else None,
        })
    out.sort(key=lambda x: (-x["n"], x["kind"]))
    return out


def _analyze_by_strategy(exec_rows, attempt_rows) -> list[dict]:
    attempt_task_keys = {(r["install_id"], r["task_id"]) for r in attempt_rows if r.get("task_id") is not None}
    strat_source = list(attempt_rows) + [
        r for r in exec_rows
        if r.get("task_id") is None or (r["install_id"], r["task_id"]) not in attempt_task_keys
    ]
    groups = defaultdict(list)
    for r in strat_source:
        groups[(r.get("strategy") or "direct").strip() or "direct"].append(r)
    out = []
    for sname, grp in groups.items():
        sp = sum(1 for r in grp if (r.get("status") or "").lower() in ("passed", "succeeded", "ok"))
        sf = sum(1 for r in grp if (r.get("status") or "").lower() in ("failed", "error", "timeout", "loop_guard", "escalated"))
        sd = sp + sf
        s_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        s_tok = sum(max(0, int(r.get("tokens") or 0)) for r in grp if not bool(r.get("cache_hit")))
        out.append({
            "strategy": sname,
            "n": len(grp),
            "succeeded": sp,
            "failed": sf,
            "decided_n": sd,
            "success_rate": round(sp / sd, 4) if sd > 0 else None,
            "avg_ms": round(sum(s_ms) / len(s_ms), 1) if s_ms else None,
            "total_tokens": s_tok,
        })
    out.sort(key=lambda x: (-x["n"], x["strategy"]))
    return out


def _analyze_by_tester(exec_rows, matched_pkgs) -> list[dict]:
    groups = defaultdict(list)
    for r in exec_rows:
        groups[r.get("install_id") or "unknown"].append(r)
    pkgs_by_tester = defaultdict(list)
    for p in matched_pkgs:
        pkgs_by_tester[p["install_id"]].append(p)
    out = []
    for iid, grp in groups.items():
        tp = sum(1 for r in grp if r.get("status") == "passed")
        tf = sum(1 for r in grp if r.get("status") == "failed")
        td = tp + tf
        t_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
        t_pkgs = pkgs_by_tester.get(iid, [])
        out.append({
            "install_id": iid,
            "tester_alias": t_pkgs[0]["tester_alias"] if t_pkgs else "",
            "packages_n": len(t_pkgs),
            "hardware_gpus": sorted({r.get("hardware_gpu") or "none" for r in grp}),
            "framework_versions": sorted({r.get("framework_version") or "" for r in grp if r.get("framework_version")}),
            "n": len(grp),
            "passed": tp,
            "failed": tf,
            "decided_n": td,
            "pass_rate": round(tp / td, 4) if td > 0 else None,
            "avg_ms": round(sum(t_ms) / len(t_ms), 1) if t_ms else None,
        })
    out.sort(key=lambda x: (-x["n"], x["install_id"]))
    return out


def _analyze_comparability(rows, matched_pkgs) -> dict:
    hw_gpus = sorted({r.get("hardware_gpu") or "none" for r in rows}) if rows else []
    hw_sigs = set()
    fw_versions = {r["framework_version"] for r in rows if r.get("framework_version")}
    strat_versions = set()
    for p in matched_pkgs:
        if p.get("framework_version"):
            fw_versions.add(p["framework_version"])
        if p.get("strategy_version"):
            strat_versions.add(p["strategy_version"])
        hw_obj = _parse_json_obj(p.get("hardware_json"), {})
        hw_sigs.add((str(hw_obj.get("gpu_name") or "none"), hw_obj.get("cpu_cores"), hw_obj.get("ram_gb")))

    sorted_fw, sorted_strat = sorted(fw_versions), sorted(strat_versions)
    het_hw = len(hw_gpus) > 1 or len(hw_sigs) > 1
    het_fw = len(sorted_fw) > 1
    het_strat = len(sorted_strat) > 1

    warnings = []
    if het_hw:
        warnings.append(
            f"当前样本跨多套异构硬件环境（GPU: {', '.join(hw_gpus) or '多配置'}），"
            "直接对比耗时与吞吐存在硬件差异干扰，建议按 gpu 筛选后再做横向对照。"
        )
    if het_fw:
        warnings.append(
            f"当前样本跨多个框架版本（{', '.join(sorted_fw)}），"
            "不同版本调度/策略实现可能存在差异，建议按 framework_version 筛选后对比。"
        )
    if het_strat:
        warnings.append(
            f"当前样本跨多个策略版本（{', '.join(sorted_strat)}），请注意策略变更带来的结果差异。"
        )
    return {
        "comparable": not (het_hw or het_fw or het_strat),
        "heterogeneous_hardware": het_hw,
        "heterogeneous_framework": het_fw,
        "heterogeneous_strategy": het_strat,
        "hardware_gpus": hw_gpus,
        "framework_versions": sorted_fw,
        "strategy_versions": sorted_strat,
        "warnings": warnings,
        "message": " ".join(warnings),
    }


def _validate_zip_member_name(name: str) -> str | None:
    """Return error reason if a ZIP member name is unsafe (zip-slip / absolute / backslash / drive)."""
    if not name or "\x00" in name:
        return "ZIP 条目名无效或包含空字节"
    if "\\" in name:
        return f"检测到非法反斜杠路径（疑似 Zip-Slip）：{name}"
    if name.startswith("/"):
        return f"检测到绝对路径（疑似 Zip-Slip）：{name}"
    if re.match(r"^[A-Za-z]:", name) or ":" in name.split("/", 1)[0]:
        return f"检测到盘符路径（疑似 Zip-Slip）：{name}"
    parts = [p for p in name.split("/") if p != ""]
    if any(p in ("..", ".") for p in parts):
        return f"检测到目录穿越路径（疑似 Zip-Slip）：{name}"
    return None


def _compute_record_uid(install_id: str, record_type: str, original_id, ts: str) -> str:
    payload = f"{install_id}|{record_type}|{original_id}|{ts}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_int_or_none(val) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


class ResearchStore:
    """Offline Researcher Mode SQLite store (isolated from tester's main DB)."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect(write=False) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as db:
            self._init_schema(db)

    @contextmanager
    def connect(self, write: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _init_schema(db: sqlite3.Connection):
        db.execute("""
            CREATE TABLE IF NOT EXISTS packages (
                package_id TEXT PRIMARY KEY,
                install_id TEXT,
                tester_alias TEXT,
                schema_version TEXT,
                framework_version TEXT,
                strategy_version TEXT,
                hardware_json TEXT,
                filters_json TEXT,
                counts_json TEXT,
                created TEXT,
                imported_at TEXT,
                source_name TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS research_records (
                record_uid TEXT PRIMARY KEY,
                package_id TEXT,
                install_id TEXT,
                record_type TEXT,
                project_hash TEXT,
                task_id INTEGER,
                kind TEXT,
                scheduling_mode TEXT,
                strategy TEXT,
                strategy_mode TEXT,
                model TEXT,
                worker_tier TEXT,
                hardware_gpu TEXT,
                framework_version TEXT,
                experiment TEXT,
                status TEXT,
                ms INTEGER,
                tokens INTEGER,
                prompt_tokens INTEGER,
                cached_tokens INTEGER,
                jev_used INTEGER,
                jev_ms INTEGER,
                attempts INTEGER,
                cache_hit INTEGER,
                high_end_ai INTEGER,
                error_type TEXT,
                ts TEXT,
                raw_json TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_pkg ON research_records(package_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_install ON research_records(install_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_type ON research_records(record_type)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_mode ON research_records(scheduling_mode)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_model ON research_records(model)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_gpu ON research_records(hardware_gpu)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_fw ON research_records(framework_version)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_exp ON research_records(experiment)")

    @staticmethod
    def _reject(error: str, *, package_id: str = "", install_id: str = "", warnings=None) -> dict:
        return {
            "ok": False,
            "error": error,
            "package_id": package_id,
            "install_id": install_id,
            "duplicate_package": False,
            "inserted_records": 0,
            "skipped_duplicates": 0,
            "warnings": list(warnings or ()),
        }

    def import_zip_file(self, file_path: str | Path) -> dict:
        """Import an offline Alpha ZIP file from local disk."""
        p = Path(file_path)
        if not p.is_file():
            return self._reject(f"文件不存在：{p.name}")
        return self.import_zip_bytes(p.read_bytes(), source_name=p.name)

    def import_zip_bytes(self, zip_bytes: bytes, source_name: str = "") -> dict:
        """Validate and import an Alpha ZIP package into the isolated ResearchStore DB."""
        if not isinstance(zip_bytes, (bytes, bytearray, memoryview)) or len(zip_bytes) == 0:
            return self._reject("输入不是有效的非空 ZIP 字节流")

        raw_bytes = bytes(zip_bytes)
        buf = io.BytesIO(raw_bytes)
        if not zipfile.is_zipfile(buf):
            return self._reject("文件不是合法的 ZIP 压缩包")
        buf.seek(0)

        members: dict[str, bytes] = {}
        try:
            with zipfile.ZipFile(buf, mode="r") as zf:
                infos = zf.infolist()
                if len(infos) == 0:
                    return self._reject("ZIP 压缩包为空")
                if len(infos) > MAX_ZIP_ENTRIES:
                    return self._reject(
                        f"ZIP 条目数过多（{len(infos)} > {MAX_ZIP_ENTRIES}），疑似 Zip-Bomb，已拒绝导入"
                    )

                declared_total = 0
                for info in infos:
                    err = _validate_zip_member_name(info.filename)
                    if err:
                        return self._reject(err)
                    if info.flag_bits & 0x1:
                        return self._reject("不支持导入加密 ZIP 包")
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        return self._reject(f"ZIP 包含符号链接条目，已拒绝：{info.filename}")
                    declared_total += max(0, int(info.file_size or 0))
                    if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                        return self._reject(
                            f"ZIP 解压体积超过安全上限（50 MB），疑似 Zip-Bomb，已拒绝导入"
                        )

                actual_total = 0
                for info in infos:
                    if info.is_dir():
                        continue
                    out = bytearray()
                    with zf.open(info, "r") as stream:
                        while True:
                            chunk = stream.read(_READ_CHUNK_SIZE)
                            if not chunk:
                                break
                            actual_total += len(chunk)
                            if actual_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                                return self._reject(
                                    "ZIP 实际解压体积超过安全上限（50 MB），疑似 Zip-Bomb，已拒绝导入"
                                )
                            out.extend(chunk)
                    members[info.filename] = bytes(out)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, OSError, ValueError) as exc:
            return self._reject(f"ZIP 解析失败：{exc}")

        if "manifest.json" not in members:
            return self._reject("缺少必需文件 manifest.json")
        try:
            manifest = json.loads(members["manifest.json"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return self._reject(f"manifest.json 不是合法的 UTF-8 JSON：{exc}")
        if not isinstance(manifest, dict):
            return self._reject("manifest.json 顶层必须是 JSON 对象")

        schema_version = str(manifest.get("schema_version") or "").strip()
        if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            return self._reject(
                f"不支持的 schema_version：{schema_version or '(空)'}，仅支持 {', '.join(SUPPORTED_SCHEMA_VERSIONS)}"
            )

        package_id = _scrub_string(str(manifest.get("package_id") or "").strip(), max_len=64)
        install_id = _scrub_string(str(manifest.get("install_id") or "").strip(), max_len=64)
        if not package_id or not install_id:
            return self._reject("manifest.json 缺少有效的 package_id 或 install_id")

        checksums = manifest.get("checksums")
        if not isinstance(checksums, dict) or not checksums:
            return self._reject("manifest.json 缺少有效的 checksums 校验表")
        if "records.json" not in checksums:
            return self._reject("manifest.json 校验表缺少 records.json 摘要")

        for member_name, expected_sha in checksums.items():
            if not isinstance(member_name, str) or not isinstance(expected_sha, str):
                return self._reject("manifest.json checksums 格式无效", package_id=package_id, install_id=install_id)
            if member_name not in members:
                return self._reject(
                    f"校验表声明的成员缺失：{member_name}",
                    package_id=package_id,
                    install_id=install_id,
                )
            actual_sha = hashlib.sha256(members[member_name]).hexdigest()
            if actual_sha.lower() != expected_sha.strip().lower():
                return self._reject(
                    f"文件 {member_name} SHA-256 校验不匹配（疑似损坏或被篡改）",
                    package_id=package_id,
                    install_id=install_id,
                )

        if "records.json" not in members:
            return self._reject("缺少必需文件 records.json", package_id=package_id, install_id=install_id)
        try:
            records_obj = json.loads(members["records.json"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return self._reject(f"records.json 解析失败：{exc}", package_id=package_id, install_id=install_id)

        if isinstance(records_obj, dict):
            records_list = records_obj.get("records")
        elif isinstance(records_obj, list):
            records_list = records_obj
        else:
            records_list = None
        if not isinstance(records_list, list):
            return self._reject("records.json 缺少有效的 records 数组", package_id=package_id, install_id=install_id)

        if "summary.json" in members:
            try:
                json.loads(members["summary.json"].decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                return self._reject(f"summary.json 解析失败：{exc}", package_id=package_id, install_id=install_id)

        hw = scrub_paths_and_pii(manifest.get("hardware") if isinstance(manifest.get("hardware"), dict) else {})
        gpu_label = _scrub_string(str(hw.get("gpu_name") or "").strip(), max_len=100) or "none"
        fw_ver = _scrub_string(str(manifest.get("framework_version") or "").strip(), max_len=32)
        strat_ver = _scrub_string(str(manifest.get("strategy_version") or "").strip(), max_len=32)
        tester_alias = _scrub_string(str(manifest.get("tester_alias") or "").strip(), max_len=48)
        filters_obj = scrub_paths_and_pii(manifest.get("filters") if isinstance(manifest.get("filters"), dict) else {})
        counts_obj = scrub_paths_and_pii(manifest.get("counts") if isinstance(manifest.get("counts"), dict) else {})
        created = _scrub_string(str(manifest.get("created") or "").strip(), max_len=48)
        clean_source = Path(str(source_name)).name[:120] if source_name else ""

        warnings = []
        inserted = 0
        skipped = 0

        with self.connect(write=True) as db:
            exists = db.execute("SELECT 1 FROM packages WHERE package_id=?", (package_id,)).fetchone()
            if exists is not None:
                return {
                    "ok": True,
                    "error": "",
                    "package_id": package_id,
                    "install_id": install_id,
                    "duplicate_package": True,
                    "inserted_records": 0,
                    "skipped_duplicates": len(records_list),
                    "warnings": ["该 package_id 已导入过，已跳过重复导入"],
                }

            db.execute(
                """
                INSERT INTO packages (
                    package_id, install_id, tester_alias, schema_version,
                    framework_version, strategy_version, hardware_json,
                    filters_json, counts_json, created, imported_at, source_name
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    package_id,
                    install_id,
                    tester_alias,
                    schema_version,
                    fw_ver,
                    strat_ver,
                    json.dumps(hw, ensure_ascii=False, sort_keys=True),
                    json.dumps(filters_obj, ensure_ascii=False, sort_keys=True),
                    json.dumps(counts_obj, ensure_ascii=False, sort_keys=True),
                    created,
                    now(),
                    clean_source,
                ),
            )

            for idx, item in enumerate(records_list):
                if not isinstance(item, dict):
                    warnings.append(f"跳过第 {idx} 条非对象记录")
                    continue
                safe_item = scrub_paths_and_pii(item, strip_raw_fields=True, max_str_len=500)
                rec_type = _scrub_string(str(safe_item.get("record_type") or "unknown").strip().lower(), max_len=32)
                orig_id = safe_item.get("original_id")
                if orig_id is None or orig_id == "":
                    orig_id = safe_item.get("id")
                if orig_id is None or orig_id == "":
                    orig_id = safe_item.get("task_id")
                if orig_id is None or orig_id == "":
                    orig_id = hashlib.sha256(
                        json.dumps(safe_item, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest()[:16]
                ts_val = _scrub_string(str(safe_item.get("ts") or "").strip(), max_len=48)
                uid = _compute_record_uid(install_id, rec_type, orig_id, ts_val)

                cur = db.execute(
                    """
                    INSERT OR IGNORE INTO research_records (
                        record_uid, package_id, install_id, record_type, project_hash,
                        task_id, kind, scheduling_mode, strategy, strategy_mode,
                        model, worker_tier, hardware_gpu, framework_version,
                        experiment, status, ms, tokens, prompt_tokens, cached_tokens,
                        jev_used, jev_ms, attempts, cache_hit, high_end_ai,
                        error_type, ts, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        uid,
                        package_id,
                        install_id,
                        rec_type,
                        _scrub_string(str(safe_item.get("project_hash") or ""), max_len=64),
                        _safe_int_or_none(safe_item.get("task_id")),
                        _scrub_string(str(safe_item.get("kind") or ""), max_len=32),
                        _scrub_string(str(safe_item.get("scheduling_mode") or "").strip().lower(), max_len=32),
                        _scrub_string(str(safe_item.get("strategy") or ""), max_len=64),
                        _scrub_string(str(safe_item.get("strategy_mode") or ""), max_len=32),
                        _scrub_string(str(safe_item.get("model") or ""), max_len=120),
                        _scrub_string(str(safe_item.get("worker_tier") or ""), max_len=32),
                        gpu_label,
                        fw_ver,
                        _scrub_string(str(safe_item.get("experiment") or ""), max_len=120),
                        _scrub_string(str(safe_item.get("status") or ""), max_len=32),
                        _safe_int_or_none(safe_item.get("ms")),
                        _safe_int_or_none(safe_item.get("tokens")),
                        _safe_int_or_none(safe_item.get("prompt_tokens")),
                        _safe_int_or_none(safe_item.get("cached_tokens")),
                        _safe_int_or_none(safe_item.get("jev_used")),
                        _safe_int_or_none(safe_item.get("jev_ms")),
                        _safe_int_or_none(safe_item.get("attempts")),
                        _safe_int_or_none(safe_item.get("cache_hit")),
                        _safe_int_or_none(safe_item.get("high_end_ai")),
                        _scrub_string(str(safe_item.get("error_type") or ""), max_len=64),
                        ts_val,
                        json.dumps(safe_item, ensure_ascii=False, sort_keys=True),
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1

        if skipped > 0:
            warnings.append(f"自动去重跳过 {skipped} 条重叠记录")

        return {
            "ok": True,
            "error": "",
            "package_id": package_id,
            "install_id": install_id,
            "duplicate_package": False,
            "inserted_records": inserted,
            "skipped_duplicates": skipped,
            "warnings": warnings,
        }

    def list_packages(self, install_id: str | None = None, limit: int = 200) -> list[dict]:
        """List imported Alpha packages, newest first."""
        lim = max(1, min(int(limit or 200), 1000))
        with self.connect() as db:
            if install_id:
                rows = _fetch_dicts(
                    db,
                    "SELECT * FROM packages WHERE install_id=? ORDER BY imported_at DESC, package_id DESC LIMIT ?",
                    (install_id.strip(), lim),
                )
            else:
                rows = _fetch_dicts(
                    db,
                    "SELECT * FROM packages ORDER BY imported_at DESC, package_id DESC LIMIT ?",
                    (lim,),
                )
        out = []
        for r in rows:
            out.append({
                "package_id": r["package_id"],
                "install_id": r["install_id"],
                "tester_alias": r["tester_alias"] or "",
                "schema_version": r["schema_version"] or "",
                "framework_version": r["framework_version"] or "",
                "strategy_version": r["strategy_version"] or "",
                "hardware": _parse_json_obj(r.get("hardware_json"), {}),
                "filters": _parse_json_obj(r.get("filters_json"), {}),
                "counts": _parse_json_obj(r.get("counts_json"), {}),
                "created": r["created"] or "",
                "imported_at": r["imported_at"] or "",
                "source_name": r["source_name"] or "",
            })
        return out

    def delete_package(self, package_id: str) -> dict:
        """Delete one imported package and all its records."""
        pid = (package_id or "").strip()
        if not pid:
            raise ValueError("package_id 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE package_id=?", (pid,)).rowcount or 0)
            del_pkg = int(db.execute("DELETE FROM packages WHERE package_id=?", (pid,)).rowcount or 0)
        return {
            "ok": True,
            "package_id": pid,
            "deleted_packages": del_pkg,
            "deleted_records": del_rec,
        }

    def delete_tester(self, install_id: str) -> dict:
        """Delete all packages and records associated with one anonymous tester `install_id`."""
        iid = (install_id or "").strip()
        if not iid:
            raise ValueError("install_id 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE install_id=?", (iid,)).rowcount or 0)
            del_pkg = int(db.execute("DELETE FROM packages WHERE install_id=?", (iid,)).rowcount or 0)
        return {
            "ok": True,
            "install_id": iid,
            "deleted_packages": del_pkg,
            "deleted_records": del_rec,
        }

    def delete_experiment(self, experiment: str) -> dict:
        """Delete all research records matching `experiment` (and prune empty experiment-scoped packages)."""
        exp = (experiment or "").strip()
        if not exp:
            raise ValueError("experiment 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE experiment=?", (exp,)).rowcount or 0)
            # Prune packages whose filter targeted this experiment and now have 0 records
            del_pkg = 0
            pkgs = _fetch_dicts(db, "SELECT package_id, filters_json FROM packages")
            for p in pkgs:
                fobj = _parse_json_obj(p.get("filters_json"), {})
                if fobj.get("experiment") == exp:
                    rem = int(
                        db.execute(
                            "SELECT count(*) FROM research_records WHERE package_id=?",
                            (p["package_id"],),
                        ).fetchone()[0]
                    )
                    if rem == 0:
                        del_pkg += int(
                            db.execute("DELETE FROM packages WHERE package_id=?", (p["package_id"],)).rowcount or 0
                        )
        return {
            "ok": True,
            "experiment": exp,
            "deleted_records": del_rec,
            "deleted_packages": del_pkg,
        }

    @staticmethod
    def _normalize_analyze_filters(filters) -> dict:
        f = filters if isinstance(filters, dict) else {}
        out = {}
        for key in (
            "install_id",
            "gpu",
            "model",
            "framework_version",
            "kind",
            "scheduling_mode",
            "experiment",
        ):
            val = f.get(key)
            if isinstance(val, str):
                val = val.strip()
                if val and val.lower() != "all":
                    out[key] = val.lower() if key == "scheduling_mode" else val
        return out


    def analyze(self, filters: dict | None = None) -> dict:
        """Aggregate cross-tester metrics with filtering and heterogeneity comparability warnings."""
        nf = self._normalize_analyze_filters(filters)
        clauses, params = [], []
        for fk in ("install_id", "model", "framework_version", "kind", "scheduling_mode", "experiment"):
            if fk in nf:
                clauses.append(f"{fk}=?")
                params.append(nf[fk])
        if "gpu" in nf:
            clauses.append("LOWER(hardware_gpu)=LOWER(?)")
            params.append(nf["gpu"])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as db:
            rows = _fetch_dicts(db, f"SELECT * FROM research_records {where} ORDER BY ts ASC, record_uid ASC", tuple(params))
            all_pkgs = _fetch_dicts(db, "SELECT * FROM packages ORDER BY imported_at DESC")

        pkgs_by_id = {p["package_id"]: p for p in all_pkgs}
        matched_pkg_ids = {r["package_id"] for r in rows if r.get("package_id")}
        matched_pkgs = all_pkgs if (not rows and not nf) else [pkgs_by_id[pid] for pid in matched_pkg_ids if pid in pkgs_by_id]

        by_type = defaultdict(list)
        for r in rows:
            by_type[r.get("record_type") or "unknown"].append(r)

        task_rows, attempt_rows, tel_rows, esc_rows, exp_rows = (
            by_type["task"], by_type["attempt"], by_type["telemetry"], by_type["escalation"], by_type["experiment"]
        )
        covered_task_keys = {(r["install_id"], r["task_id"]) for r in task_rows if r.get("task_id") is not None}
        fallback_exec_rows = [
            r for r in tel_rows
            if r.get("task_id") is None or (r["install_id"], r["task_id"]) not in covered_task_keys
        ]
        exec_rows = task_rows + fallback_exec_rows

        return {
            "generated_at": now(),
            "filters": nf,
            "package_count": len(matched_pkgs),
            "tester_count": len({r["install_id"] for r in rows if r.get("install_id")}),
            "record_counts": {
                "total": len(rows),
                "task": len(task_rows),
                "attempt": len(attempt_rows),
                "telemetry": len(tel_rows),
                "experiment": len(exp_rows),
                "escalation": len(esc_rows),
            },
            "overview": _analyze_overview(exec_rows, tel_rows, fallback_exec_rows, esc_rows),
            "by_scheduling_mode": _analyze_by_scheduling_mode(exec_rows),
            "by_model": _analyze_by_model(exec_rows),
            "by_hardware": _analyze_by_hardware(exec_rows),
            "by_kind": _analyze_by_kind(exec_rows),
            "by_strategy": _analyze_by_strategy(exec_rows, attempt_rows),
            "by_tester": _analyze_by_tester(exec_rows, matched_pkgs),
            "comparability_notice": _analyze_comparability(rows, matched_pkgs),
        }


__all__ = [
    "ALL_CATEGORIES",
    "CSV_FIELDS",
    "FRAMEWORK_VERSION",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "PRIVACY_ATTESTATION",
    "ResearchStore",
    "SCHEMA_VERSION",
    "STRATEGY_VERSION",
    "SUPPORTED_SCHEMA_VERSIONS",
    "delete_collected_data",
    "export_zip_package",
    "get_alpha_settings",
    "hardware_profile",
    "init_alpha",
    "preview_export",
    "scrub_paths_and_pii",
    "set_alpha_settings",
]
