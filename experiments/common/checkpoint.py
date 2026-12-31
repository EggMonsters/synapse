"""Shared checkpointing, provenance hashing, and resume-compatibility guards."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import experiments.common.telemetry_hw as telemetry_hw
from synapse_core.common import get_repo_root, sha256_file, sha256_text, utc_now

ENGINE_COMPAT_KEYS: tuple[str, ...] = (
    "engine_brand",
    "engine_version",
    "model",
    "context_window",
    "max_seq",
    "kv_label",
    "spec_label",
)


class ResumeMismatchError(ValueError):
    """Raised when a checkpoint is missing verifiable metadata or mismatches current config."""


def git_head_sha(repo_dir: Path | None = None) -> str:
    """Return current git HEAD SHA or ``'unknown'`` when unavailable."""
    target = repo_dir or get_repo_root()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def runner_script_sha256(script_path: Path | None = None) -> str:
    """Return a 24-hex-char SHA-256 digest of a runner script for provenance."""
    target = script_path or Path(__file__).resolve()
    try:
        return sha256_file(target)[:24]
    except OSError:
        return "unknown"


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write checkpoint JSON preserving completed archives on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def guard_checkpoint_path(
    cp_file: Path | None,
    section_key: str,
    *,
    resume: bool,
    allow_shared_existing: bool = False,
) -> None:
    """Refuse overwriting an existing output/archive file unless ``--resume`` or sharing a fresh file."""
    if cp_file is None or resume or not cp_file.exists():
        return
    if not allow_shared_existing:
        raise ResumeMismatchError(
            f"输出文件 {cp_file} 已存在；未指定 --resume 禁止覆盖既有结果或旧归档。请更换 --out 路径或显式传入 --resume。"
        )
    try:
        doc = json.loads(cp_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ResumeMismatchError(f"无法读取既有检查点 {cp_file}: {exc}") from exc
    if not isinstance(doc, dict) or section_key in doc:
        raise ResumeMismatchError(
            f"输出文件 {cp_file} 已包含 {section_key} 或非结构化对象；未指定 --resume 禁止覆盖。"
        )


def update_checkpoint_section(cp_file: Path, section_key: str, section_payload: dict[str, Any]) -> None:
    """Atomically update a single section in a checkpoint JSON while preserving sibling sections."""
    doc: dict[str, Any] = {}
    if cp_file.is_file():
        try:
            loaded = json.loads(cp_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, ValueError):
            doc = {}
    if cp_file.is_file() and doc.get(section_key) == section_payload:
        return
    doc[section_key] = section_payload
    atomic_write_json(cp_file, doc)


def engine_compat_fingerprint(engine_meta: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(engine_meta, dict):
        return {}
    return {
        k: engine_meta[k]
        for k in ENGINE_COMPAT_KEYS
        if engine_meta.get(k) is not None and engine_meta.get(k) != ""
    }


def check_resume_engine_compat(
    prev_run_meta: dict[str, Any] | None,
    current_engine_meta: dict[str, Any] | None,
    cp_file: Path,
) -> None:
    """Reject resuming a local live run if original engine provenance is missing or incompatible."""
    prev_eng = engine_compat_fingerprint(
        prev_run_meta.get("engine_metadata") if isinstance(prev_run_meta, dict) else None
    )
    if not prev_eng:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 缺少可核验的原始本机引擎配置（run_meta.engine_metadata），"
            "无法确认前后运行环境一致；已拒绝在本机实跑模式下续跑并保留原文件，请改用新的 --out 输出路径。"
        )
    cur_eng = engine_compat_fingerprint(current_engine_meta)
    if not cur_eng:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 记录了本机引擎配置 {prev_eng}，但当前无法获取可比对的本机引擎元数据；"
            "已拒绝续跑并保留原文件，请确认本机引擎可用或改用新的 --out 输出路径。"
        )
    if prev_eng == cur_eng:
        return
    mismatches = [
        f"{key}: checkpoint={prev_eng.get(key)!r} != current={cur_eng.get(key)!r}"
        for key in sorted(set(prev_eng.keys()) | set(cur_eng.keys()))
        if prev_eng.get(key) != cur_eng.get(key)
    ]
    raise ResumeMismatchError(
        f"检查点 {cp_file} 本机引擎配置不兼容，已拒绝续跑并保留原文件：" + "; ".join(mismatches)
    )


def build_run_meta(
    *,
    dry_run: bool,
    is_remote: bool,
    engine_metadata: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    runner_path: Path | None = None,
    git_sha_fn=None,
    runner_sha_fn=None,
    gpu_sampler=None,
) -> dict[str, Any]:
    sha_getter = git_sha_fn or git_head_sha
    rsha_getter = runner_sha_fn or (lambda: runner_script_sha256(runner_path))
    gpu_fn = (lambda: telemetry_hw.safe_sample_gpu_telemetry(gpu_sampler)) if gpu_sampler else telemetry_hw.safe_sample_gpu_telemetry
    meta: dict[str, Any] = {
        "started_at": utc_now(),
        "git_sha": sha_getter(),
        "runner_sha256": rsha_getter(),
        "dry_run": bool(dry_run),
        "engine_metadata": copy.deepcopy(engine_metadata) if isinstance(engine_metadata, dict) else {},
        "gpu_initial": gpu_fn() if (not dry_run and not is_remote) else None,
    }
    if extra:
        meta.update(extra)
    return meta


def resolve_resume_provenance(
    *,
    resumed_from_existing: bool,
    prev_block: dict[str, Any] | None,
    dry_run: bool,
    is_remote: bool,
    current_engine_meta: dict[str, Any],
    existing_count: int,
    pending_keys: list[tuple[Any, ...]],
    extra_meta: dict[str, Any] | None = None,
    runner_path: Path | None = None,
    git_sha_fn=None,
    runner_sha_fn=None,
    gpu_sampler=None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, str | None]:
    """Preserve initial ``run_meta`` across resumes and record each partial resume separately."""
    sha_getter = git_sha_fn or git_head_sha
    rsha_getter = runner_sha_fn or (lambda: runner_script_sha256(runner_path))
    gpu_fn = (lambda: telemetry_hw.safe_sample_gpu_telemetry(gpu_sampler)) if gpu_sampler else telemetry_hw.safe_sample_gpu_telemetry
    if not resumed_from_existing:
        return (
            build_run_meta(
                dry_run=dry_run,
                is_remote=is_remote,
                engine_metadata=current_engine_meta,
                extra=extra_meta,
                runner_path=runner_path,
                git_sha_fn=sha_getter,
                runner_sha_fn=rsha_getter,
                gpu_sampler=gpu_sampler,
            ),
            [],
            None,
            None,
        )
    prev = prev_block if isinstance(prev_block, dict) else {}
    prev_rm = prev.get("run_meta")
    run_meta = copy.deepcopy(prev_rm) if isinstance(prev_rm, dict) else {"legacy_checkpoint": True, "git_sha": "unknown"}
    resume_runs = [copy.deepcopy(item) for item in (prev.get("resume_runs") or []) if isinstance(item, dict)]
    base_timestamp = prev.get("timestamp") if isinstance(prev.get("timestamp"), str) else None
    resume_record: dict[str, Any] | None = None
    if pending_keys:
        resume_record = {
            "timestamp": utc_now(),
            "git_sha": sha_getter(),
            "runner_sha256": rsha_getter(),
            "engine_metadata": copy.deepcopy(current_engine_meta),
            "gpu_initial": gpu_fn() if (not dry_run and not is_remote) else None,
            "existing_count": existing_count,
            "pending_keys": [list(k) for k in pending_keys],
            "added_keys": [],
            "added_count": 0,
            "aborted_keys": [],
        }
        resume_runs.append(resume_record)
    return run_meta, resume_runs, resume_record, base_timestamp


__all__ = [
    "ENGINE_COMPAT_KEYS",
    "ResumeMismatchError",
    "atomic_write_json",
    "build_run_meta",
    "check_resume_engine_compat",
    "engine_compat_fingerprint",
    "git_head_sha",
    "guard_checkpoint_path",
    "resolve_resume_provenance",
    "runner_script_sha256",
    "sha256_file",
    "sha256_text",
    "update_checkpoint_section",
    "utc_now",
]
