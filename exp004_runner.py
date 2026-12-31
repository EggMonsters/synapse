"""Synapse EXP-004 Gate-0 verifier and local/cloud pilot harness.

Implements the preregistered experimental guardrails from docs/EXP_004_PROTOCOL.md:
- Gate 0 (`--gate0`): validates tasks.csv, blocks.csv, and every problem package
  under benchmarks/exp004/problems/C01..C20 in isolated temporary directories
  (starter must fail hidden tests, reference must pass 100% of public & hidden
  tests, zero leakage of oracle/defect hints in starter snapshots).
- EXP-004-R offline check (`--pilot-r-offline`): model-free disk-fingerprint
  invalidation test using cache_manager.py across LOG/FLOW probes and R01-R20.
- EXP-004-K (`--pilot-k`): P0 vs P1 prefix ordering with strict missing-value
  preservation (never coerces missing cached_tokens to 0), natural-cache tagging
  for cloud endpoints, and dry-run support.
- EXP-004-R (`--pilot-r`): 4-arm (R00/R01/R10/R11) read-only cache & invalidation
  pilot supporting local or cloud Worker + local loopback Jev, with immediate
  halt on stale-artifact hit.
- EXP-004-C (`--pilot-c`): equal-budget C001 (optimized single-agent) vs C101
  (fixed module DAG) harness (plus optional N/C011/C111) with identical
  multi-file submission parser, continuation/repair budget accounting, and
  single post-delivery hidden test.
- EXP-004-DS (`--pilot-ds`): 3-arm cloud cost comparison (D single-agent,
  W fixed DAG without planner, G fixed DAG + 1 planner call billed to the same
  task budget) with peak/off-peak/no-cache counterfactual cost reporting.
- EXP-004-J classify (`--pilot-j-classify`): 50-task zero-cloud-cost dual-path
  classification benchmark (Python rules vs sync Jev) reporting per-kind
  accuracy, explicit/implicit split, confusion matrix, and macro-F1.

Safety guarantees:
- Pure Python 3.10+ stdlib + local Synapse modules; zero third-party deps.
- Default paid budget is $0.00 (`--max-usd 0`). Non-loopback endpoints are
  strictly refused unless `--allow-remote`, `--pricing <file>`, and
  `--max-usd > 0` are all explicitly supplied.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cache_manager
import context_assembler
import experiment_config
import models
import providers
import quality_gates

ROOT = Path(__file__).resolve().parent
EXP004_DIR = ROOT / "benchmarks" / "exp004"
TASKS_CSV = EXP004_DIR / "tasks.csv"
BLOCKS_CSV = EXP004_DIR / "blocks.csv"
PROBLEMS_DIR = EXP004_DIR / "problems"
PROTOCOL_VERSION = "exp004.v1"

PILOT_R_PROBES: dict[str, dict[str, str]] = {
    "LOG": {
        "id": "PILOT_LOG_R",
        "family": "LOG",
        "kind": "review",
        "cue": "explicit",
        "prompt": "审查默认条数是否符合 3 条的约定，给出实际数字和结论。",
        "oracle": "v0=5 不符合；v1=3 符合。",
        "v0": "def top():\n    return 5\n",
        "v1": "def top():\n    return 3\n",
    },
    "FLOW": {
        "id": "PILOT_FLOW_R",
        "family": "FLOW",
        "kind": "docs",
        "cue": "implicit",
        "prompt": "给使用者写一句提示，当前最多能尝试几次？",
        "oracle": "v0=2 次；v1=4 次。",
        "v0": "def attempts():\n    return 2\n",
        "v1": "def attempts():\n    return 4\n",
    },
}

K_FIXED_QUESTIONS: list[tuple[str, str]] = [
    ("entry_file", "仅用一句话指出本工程的入口文件或主包路径，不要写代码。"),
    ("public_functions", "仅列出本工程公开导出或主要模块中的 2 个核心函数/类名，不要写代码。"),
    ("error_types", "本工程在非法输入时应抛出哪种标准异常类型？只答异常名。"),
    ("default_values", "指出本工程契约中的一个关键默认参数或空输入返回值，只用一句话。"),
]

_LEAK_PATTERNS = (
    re.compile(r"#\s*defect\b", re.IGNORECASE),
    re.compile(r"#\s*bug\s*\d*\s*:", re.IGNORECASE),
    re.compile(r"\bhidden_tests\b"),
)

_UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+(.+)$", re.MULTILINE)
_FILE_HEADER_RE = re.compile(
    r"^\s*(?:###\s*FILE:|FILE:)\s*([A-Za-z0-9_./\\-]+\.py)\s*$",
    re.MULTILINE,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def git_head_sha(repo_dir: Path = ROOT) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def runner_script_sha256(script_path: Path | None = None) -> str:
    """Return a short SHA-256 digest of the runner script for provenance when git_sha is unavailable."""
    target = script_path or Path(__file__).resolve()
    try:
        return sha256_file(target)[:24]
    except OSError:
        return "unknown"


_ENGINE_COMPAT_KEYS = (
    "engine_brand",
    "engine_version",
    "model",
    "context_window",
    "max_seq",
    "kv_label",
    "spec_label",
)


def _engine_compat_fingerprint(engine_meta: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(engine_meta, dict):
        return {}
    return {
        k: engine_meta[k]
        for k in _ENGINE_COMPAT_KEYS
        if engine_meta.get(k) is not None and engine_meta.get(k) != ""
    }


def _check_resume_engine_compat(
    prev_run_meta: dict[str, Any] | None,
    current_engine_meta: dict[str, Any] | None,
    cp_file: Path,
) -> None:
    """Reject resuming a local live run if original engine provenance is missing or incompatible."""
    prev_eng = _engine_compat_fingerprint(
        prev_run_meta.get("engine_metadata") if isinstance(prev_run_meta, dict) else None
    )
    if not prev_eng:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 缺少可核验的原始本机引擎配置（run_meta.engine_metadata），"
            "无法确认前后运行环境一致；已拒绝在本机实跑模式下续跑并保留原文件，请改用新的 --out 输出路径。"
        )
    cur_eng = _engine_compat_fingerprint(current_engine_meta)
    if not cur_eng:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 记录了本机引擎配置 {prev_eng}，但当前无法获取可比对的本机引擎元数据；"
            "已拒绝续跑并保留原文件，请确认本机引擎可用或改用新的 --out 输出路径。"
        )
    if prev_eng == cur_eng:
        return
    mismatches: list[str] = []
    for key in sorted(set(prev_eng.keys()) | set(cur_eng.keys())):
        if prev_eng.get(key) != cur_eng.get(key):
            mismatches.append(f"{key}: checkpoint={prev_eng.get(key)!r} != current={cur_eng.get(key)!r}")
    raise ResumeMismatchError(
        f"检查点 {cp_file} 本机引擎配置不兼容，已拒绝续跑并保留原文件：" + "; ".join(mismatches)
    )


def load_tasks_csv(path: Path = TASKS_CSV) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_blocks_csv(path: Path = BLOCKS_CSV) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def sanitize_starter_source(text: str) -> str:
    """Strip inline '# defect ...' comments from legacy pilot starter code."""
    cleaned_lines = []
    for line in text.splitlines():
        line = re.sub(r"\s*#\s*defect\b.*$", "", line, flags=re.IGNORECASE)
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines) + ("\n" if text.endswith("\n") else "")


def sample_gpu_telemetry() -> dict[str, Any] | None:
    """Sample local GPU VRAM, temperature, and power draw via nvidia-smi (best-effort, non-fatal)."""
    smi = shutil.which("nvidia-smi")
    if not smi and os.name != "nt":
        wsl_smi = Path("/usr/lib/wsl/lib/nvidia-smi")
        if wsl_smi.is_file():
            smi = str(wsl_smi)
    if not smi:
        return None
    try:
        res = subprocess.run(
            [smi, "--query-gpu=name,memory.total,memory.used,memory.free,temperature.gpu,power.draw", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None
    if res.returncode != 0:
        return None
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 6:
        return None

    def _opt_int(val: str) -> int | None:
        try:
            v = float(val)
            return int(round(v)) if math.isfinite(v) else None
        except (ValueError, TypeError, OverflowError):
            return None

    def _opt_float(val: str) -> float | None:
        try:
            v = float(val)
            return round(v, 2) if math.isfinite(v) else None
        except (ValueError, TypeError, OverflowError):
            return None

    return {
        "gpu_name": parts[0],
        "vram_total_mib": _opt_int(parts[1]),
        "vram_used_mib": _opt_int(parts[2]),
        "vram_free_mib": _opt_int(parts[3]),
        "temp_c": _opt_float(parts[4]),
        "power_w": _opt_float(parts[5]),
    }


def _safe_sample_gpu_telemetry() -> dict[str, Any] | None:
    """Best-effort wrapper ensuring GPU telemetry faults never abort delivery or cost accounting."""
    try:
        return sample_gpu_telemetry()
    except Exception:
        return None


def _build_run_meta(
    *,
    dry_run: bool,
    is_remote: bool,
    engine_metadata: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "started_at": utc_now(),
        "git_sha": git_head_sha(),
        "runner_sha256": runner_script_sha256(),
        "dry_run": bool(dry_run),
        "engine_metadata": copy.deepcopy(engine_metadata) if isinstance(engine_metadata, dict) else {},
        "gpu_initial": _safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None,
    }
    if extra:
        meta.update(extra)
    return meta


def _resolve_resume_provenance(
    *,
    resumed_from_existing: bool,
    prev_block: dict[str, Any] | None,
    dry_run: bool,
    is_remote: bool,
    current_engine_meta: dict[str, Any],
    existing_count: int,
    pending_keys: list[tuple[Any, ...]],
    extra_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, str | None]:
    """Preserve initial run_meta across resumes and record each partial resume separately."""
    if not resumed_from_existing:
        return (
            _build_run_meta(
                dry_run=dry_run,
                is_remote=is_remote,
                engine_metadata=current_engine_meta,
                extra=extra_meta,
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
            "git_sha": git_head_sha(),
            "runner_sha256": runner_script_sha256(),
            "engine_metadata": copy.deepcopy(current_engine_meta),
            "gpu_initial": _safe_sample_gpu_telemetry() if (not dry_run and not is_remote) else None,
            "existing_count": existing_count,
            "pending_keys": [list(k) for k in pending_keys],
            "added_keys": [],
            "added_count": 0,
            "aborted_keys": [],
        }
        resume_runs.append(resume_record)
    return run_meta, resume_runs, resume_record, base_timestamp


def probe_local_engine_metadata(provider: dict[str, Any] | None) -> dict[str, Any]:
    """Query sanitized engine metadata (/health and /v1/models) from a local loopback endpoint."""
    if not provider:
        return {}
    url = str(provider.get("url") or "").rstrip("/")
    if not url or not providers.is_loopback_url(url):
        return {}
    root_url = url[:-3] if url.endswith("/v1") else url
    meta: dict[str, Any] = {}
    try:
        with urllib.request.urlopen(root_url + "/health", timeout=2) as resp:
            h = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(h, dict):
            for dst, src in (
                ("engine_brand", "brand_name"),
                ("engine_version", "version"),
                ("model", "model"),
                ("model_display", "model_display"),
                ("kv_label", "kv_label"),
                ("kv_mb", "kv_mb"),
                ("spec_label", "spec_label"),
                ("gpu_name", "gpu_name"),
                ("gpu_memory_used_gb", "gpu_memory_used_gb"),
                ("gpu_memory_total_gb", "gpu_memory_total_gb"),
                ("max_seq", "max_seq"),
                ("last_decode_tok_s", "last_decode_tok_s"),
            ):
                if src in h and h[src] is not None:
                    meta[dst] = h[src]
    except Exception:
        pass
    try:
        with urllib.request.urlopen(url + "/models", timeout=2) as resp:
            mdata = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = mdata.get("data") if isinstance(mdata, dict) else None
        if isinstance(items, list):
            target_model = str(provider.get("model") or "").strip()
            matched: dict[str, Any] | None = None
            if target_model:
                for item in items:
                    if isinstance(item, dict) and str(item.get("id") or "").strip() == target_model:
                        matched = item
                        break
            elif len(items) == 1 and isinstance(items[0], dict):
                matched = items[0]
            if matched is not None:
                for cw_key in ("context_window", "context_length", "max_model_len"):
                    cw = matched.get(cw_key)
                    if isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
                        meta["context_window"] = cw
                        break
    except Exception:
        pass
    return meta


def classify_delivery_failure(
    *,
    public_passed: bool | None,
    public_tests_intact: bool,
    hidden_pass_all: bool | None,
    budget: TaskBudget,
    requests_log: list[dict[str, Any]],
    exec_mode: str = "sandbox",
) -> str:
    """Assign a deterministic, auditable failure classification for a completed delivery."""
    if exec_mode == "export_only":
        return "export_only"
    if not public_tests_intact:
        return "public_tests_tampered"
    if hidden_pass_all:
        return "passed"
    if budget.truncations > 0:
        return "truncated_and_failed"
    if not public_passed:
        if any(req.get("unclosed") for req in requests_log):
            return "unclosed_code_block"
        if requests_log and all(not req.get("applied_files") for req in requests_log if req.get("role") != "planner"):
            return "parse_or_format_failed"
        if any(req.get("l1_ok") is False for req in requests_log):
            return "l1_gate_failed"
        if budget.exhausted:
            return "budget_exhausted_public_failed"
        return "public_failed"
    return "hidden_failed"


# ---------------------------------------------------------------------------
# Pricing, Cost Accounting & Endpoint Safety Guardrails
# ---------------------------------------------------------------------------

def load_pricing(path: str | Path, expected_model: str | None = None) -> dict[str, Any]:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取计价配置 {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("计价配置根对象必须是 JSON 对象")
    model = data.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("计价配置缺少有效 model 字段")
    if expected_model and model != expected_model:
        raise ValueError(f"计价配置 model={model!r} 与所选端点模型 {expected_model!r} 不匹配")
    source = data.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("计价配置缺少非空 source 字段")
    for section in ("peak_usd_per_1m", "offpeak_usd_per_1m"):
        obj = data.get(section)
        if not isinstance(obj, dict):
            raise ValueError(f"计价配置缺少 {section}")
        for key in ("cache_hit", "cache_miss", "output"):
            val = obj.get(key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
                raise ValueError(f"计价配置 {section}.{key} 必须是非负有限数字")
    return {
        "model": model,
        "source": source.strip(),
        "peak_usd_per_1m": {k: float(data["peak_usd_per_1m"][k]) for k in ("cache_hit", "cache_miss", "output")},
        "offpeak_usd_per_1m": {k: float(data["offpeak_usd_per_1m"][k]) for k in ("cache_hit", "cache_miss", "output")},
    }


def _load_saved_config(data_dir: str | Path | None = None) -> dict[str, Any]:
    if data_dir:
        db_path = Path(data_dir) / "tasks.sqlite3"
        if db_path.is_file():
            with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='configuration'").fetchone():
                    return providers.load(db)
        raise ValueError(f"在 {db_path} 未找到 Synapse 配置数据库")
    if experiment_config.LIVE_DB.is_file():
        return experiment_config.saved_config()
    # Fallback when running inside a sibling git worktree: check SYNAPSE_DATA env
    env_dir = os.getenv("SYNAPSE_DATA", "").strip()
    if env_dir:
        return _load_saved_config(env_dir)
    return experiment_config.saved_config()


def resolve_experiment_endpoints(
    *,
    worker_id: str | None = None,
    judge_id: str | None = None,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    data_dir: str | Path | None = None,
    require_worker: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Resolve worker & judge endpoints with strict remote-spend guardrails.

    Returns (worker_provider, judge_provider, pricing_dict, is_remote_worker).
    """
    cfg = _load_saved_config(data_dir=data_dir)
    worker = None
    is_remote = False
    pricing = None

    if require_worker:
        pid = worker_id or "local"
        worker = experiment_config.selected(cfg, pid, local=False)
        is_remote = not providers.is_loopback_url(worker["url"])
        if is_remote:
            if not allow_remote:
                raise ValueError(
                    f"端点 {pid} ({worker['url']}) 为非回环远端地址；"
                    "必须显式传入 --allow-remote、--pricing <file> 和 --max-usd <上限> 才允许调用"
                )
            if not pricing_path:
                raise ValueError("调用远端付费端点必须提供 --pricing <计价JSON路径>")
            if isinstance(max_usd, bool) or not isinstance(max_usd, (int, float)) or not math.isfinite(max_usd) or max_usd <= 0:
                raise ValueError("调用远端付费端点必须设置大于 0 的硬性费用上限 --max-usd")
            pricing = load_pricing(pricing_path, expected_model=worker["model"])
        elif pricing_path:
            pricing = load_pricing(pricing_path, expected_model=worker["model"])

    judge = None
    if judge_id:
        judge = experiment_config.selected(cfg, judge_id, local=True, judge=True)

    return worker, judge, pricing, is_remote


class BudgetExceededError(RuntimeError):
    """Raised when conservative spend reaches or would exceed --max-usd."""


class ResumeMismatchError(ValueError):
    """Raised when a checkpoint is missing verifiable metadata or mismatches current config."""


class SandboxUnavailableError(RuntimeError):
    """Raised when isolated execution is required for model code but no sandbox is available."""


class SandboxExecutionError(SandboxUnavailableError):
    """Raised when the container sandbox fails to launch or invoke the test runner."""


CHECKPOINT_SCHEMA_VERSION = "exp004.checkpoint.v2"
VALID_C_ARMS = ("N", "C001", "C101", "C011", "C111", "D", "W", "G", "L0", "L1")


def estimate_messages_max_prompt_tokens(messages: list[dict[str, str]]) -> int:
    """Strict conservative upper bound on prompt tokens before sending a paid request."""
    total_chars = sum(len(str(m.get("role") or "")) + len(str(m.get("content") or "")) for m in messages)
    return math.ceil(total_chars * 1.5) + 256


@dataclass
class CostTracker:
    pricing: dict[str, Any] | None = None
    max_usd: float = 0.0
    is_remote: bool = False

    calls: int = 0
    failed_calls: int = 0
    missing_cache_calls: int = 0
    missing_usage_calls: int = 0
    prompt_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    reserved_unaccounted_usd: float = 0.0
    role_breakdown: dict[str, dict[str, int]] = field(default_factory=dict)

    def _usd_from_totals(self, hit: int, miss: int, pt: int, out: int, rates: dict[str, float], *, use_cache: bool) -> float:
        in_cost = (hit * rates["cache_hit"] + miss * rates["cache_miss"]) if use_cache else (pt * rates["cache_miss"])
        return (in_cost + out * rates["output"]) / 1_000_000.0

    def estimate_worst_case_call_usd(self, est_prompt_tokens: int, max_output_tokens: int) -> float:
        if not self.pricing:
            return 0.0
        pt = max(0, int(est_prompt_tokens))
        out = max(0, int(max_output_tokens))
        return self._usd_from_totals(0, pt, pt, out, self.pricing["peak_usd_per_1m"], use_cache=False)

    @property
    def peak_usd(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens,
            self.cache_miss_tokens,
            self.prompt_tokens,
            self.completion_tokens,
            self.pricing["peak_usd_per_1m"],
            use_cache=True,
        )

    @property
    def peak_usd_committed(self) -> float:
        return self.peak_usd + self.reserved_unaccounted_usd

    @property
    def offpeak_usd(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens,
            self.cache_miss_tokens,
            self.prompt_tokens,
            self.completion_tokens,
            self.pricing["offpeak_usd_per_1m"],
            use_cache=True,
        )

    @property
    def peak_usd_without_cache(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens,
            self.cache_miss_tokens,
            self.prompt_tokens,
            self.completion_tokens,
            self.pricing["peak_usd_per_1m"],
            use_cache=False,
        )

    @property
    def exceeded(self) -> bool:
        return bool(self.is_remote and self.max_usd > 0 and self.peak_usd_committed >= self.max_usd)

    def check_before_call(self, *, est_prompt_tokens: int = 0, max_output_tokens: int = 0) -> float:
        """Enforce pre-call hard budget cap using conservative worst-case reservation."""
        worst_call = self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        if not (self.is_remote and self.max_usd > 0):
            return worst_call
        if self.peak_usd_committed >= self.max_usd:
            raise BudgetExceededError(
                f"已触发硬性费用上限：累计保守估算 ${self.peak_usd_committed:.6f} >= --max-usd ${self.max_usd:.6f}"
            )
        if worst_call > 0 and (self.peak_usd_committed + worst_call) > self.max_usd:
            raise BudgetExceededError(
                f"请求前保守预留拦截：已用 ${self.peak_usd_committed:.6f} + 本次最坏估算 ${worst_call:.6f} "
                f"= ${self.peak_usd_committed + worst_call:.6f} > --max-usd ${self.max_usd:.6f}"
            )
        return worst_call

    def reserve_uncertain_failure(self, est_prompt_tokens: int, max_output_tokens: int) -> float:
        """Account conservatively for a failed/timed-out paid call whose provider billing is uncertain."""
        self.failed_calls += 1
        reserve = self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        if self.is_remote and reserve > 0:
            self.reserved_unaccounted_usd += reserve
        return reserve

    def record(
        self,
        usage: dict[str, int | None],
        *,
        role: str = "worker",
        failed: bool = False,
        est_prompt_tokens: int = 0,
        max_output_tokens: int = 0,
    ) -> dict[str, float | None]:
        self.calls += 1
        if failed:
            self.failed_calls += 1
        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        usage_missing = (
            raw_pt is None or isinstance(raw_pt, bool) or not isinstance(raw_pt, int) or raw_pt < 0
            or raw_ct is None or isinstance(raw_ct, bool) or not isinstance(raw_ct, int) or raw_ct < 0
        )
        if usage_missing:
            self.missing_usage_calls += 1
            if self.is_remote and self.pricing:
                self.reserved_unaccounted_usd += self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        pt = int(raw_pt) if (isinstance(raw_pt, int) and not isinstance(raw_pt, bool) and raw_pt >= 0) else 0
        ct = int(raw_ct) if (isinstance(raw_ct, int) and not isinstance(raw_ct, bool) and raw_ct >= 0) else 0
        raw_rt = usage.get("reasoning_tokens")
        rt = int(raw_rt) if (isinstance(raw_rt, int) and not isinstance(raw_rt, bool) and raw_rt >= 0) else 0
        raw_hit = usage.get("cached_tokens")
        if raw_hit is None or isinstance(raw_hit, bool) or not isinstance(raw_hit, int) or raw_hit < 0 or raw_hit > pt:
            if pt > 0:
                self.missing_cache_calls += 1
            # Conservative billing when cache breakdown is missing: treat full prompt as miss
            hit = 0
            miss = pt
        else:
            hit = int(raw_hit)
            miss = max(0, pt - hit)

        self.prompt_tokens += pt
        self.cache_hit_tokens += hit
        self.cache_miss_tokens += miss
        self.completion_tokens += ct
        self.reasoning_tokens += rt

        rb = self.role_breakdown.setdefault(role, {
            "calls": 0, "prompt_tokens": 0, "cache_hit_tokens": 0,
            "cache_miss_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0,
        })
        rb["calls"] += 1
        rb["prompt_tokens"] += pt
        rb["cache_hit_tokens"] += hit
        rb["cache_miss_tokens"] += miss
        rb["completion_tokens"] += ct
        rb["reasoning_tokens"] += rt

        if not self.pricing:
            return {"peak_usd": None, "offpeak_usd": None}
        return {
            "peak_usd": round(self._usd_from_totals(hit, miss, pt, ct, self.pricing["peak_usd_per_1m"], use_cache=True), 6),
            "offpeak_usd": round(self._usd_from_totals(hit, miss, pt, ct, self.pricing["offpeak_usd_per_1m"], use_cache=True), 6),
        }

    def restore_record(self, rec: dict[str, Any], *, role: str = "worker", require_usage: bool = False) -> None:
        """Restore a request (and any per-attempt retry reserves) from a checkpoint without double-counting."""
        for ev in (rec.get("retry_events") or []):
            if ev.get("uncertain_billing"):
                self.reserve_uncertain_failure(
                    int(ev.get("est_prompt_tokens") or 0),
                    int(ev.get("max_output_tokens") or 0),
                )
            else:
                self.failed_calls += 1
        if rec.get("failed_only"):
            return
        raw_pt = rec.get("prompt_tokens")
        raw_ct = rec.get("completion_tokens")
        missing = (
            raw_pt is None or isinstance(raw_pt, bool) or not isinstance(raw_pt, int) or raw_pt < 0
            or raw_ct is None or isinstance(raw_ct, bool) or not isinstance(raw_ct, int) or raw_ct < 0
        )
        if missing:
            self.missing_usage_calls += 1
            if require_usage:
                raise ResumeMismatchError("检查点存在缺失用量的已执行付费请求，禁止继续付费续跑")
        self.record(rec, role=role)

    def to_dict(self) -> dict[str, Any]:
        peak = self.peak_usd if self.pricing else None
        peak_committed = self.peak_usd_committed if self.pricing else None
        off = self.offpeak_usd if self.pricing else None
        no_cache = self.peak_usd_without_cache if self.pricing else None
        role_costs = {}
        for role, rb in self.role_breakdown.items():
            entry = dict(rb)
            if self.pricing:
                entry["peak_usd"] = round(
                    self._usd_from_totals(
                        rb["cache_hit_tokens"], rb["cache_miss_tokens"],
                        rb["prompt_tokens"], rb["completion_tokens"],
                        self.pricing["peak_usd_per_1m"], use_cache=True,
                    ), 6,
                )
                entry["offpeak_usd"] = round(
                    self._usd_from_totals(
                        rb["cache_hit_tokens"], rb["cache_miss_tokens"],
                        rb["prompt_tokens"], rb["completion_tokens"],
                        self.pricing["offpeak_usd_per_1m"], use_cache=True,
                    ), 6,
                )
            role_costs[role] = entry
        return {
            "is_remote": self.is_remote,
            "max_usd": self.max_usd if self.is_remote else None,
            "exceeded": self.exceeded,
            "cap_policy": "pre_call_conservative_reservation" if self.is_remote else "local_unpriced",
            "pricing_source": self.pricing["source"] if self.pricing else None,
            "billing_status": "usage_estimated_unreconciled" if self.pricing else "local_unpriced",
            "calls": self.calls,
            "failed_calls": self.failed_calls,
            "missing_cache_calls": self.missing_cache_calls,
            "missing_usage_calls": self.missing_usage_calls,
            "prompt_tokens": self.prompt_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "reserved_unaccounted_usd": round(self.reserved_unaccounted_usd, 6) if self.pricing else None,
            "peak_usd": round(peak, 6) if peak is not None else None,
            "peak_usd_committed": round(peak_committed, 6) if peak_committed is not None else None,
            "offpeak_usd": round(off, 6) if off is not None else None,
            "peak_usd_without_cache": round(no_cache, 6) if no_cache is not None else None,
            "peak_cache_savings_usd": round(no_cache - peak, 6) if (no_cache is not None and peak is not None) else None,
            "by_role": role_costs,
        }


def chat_resilient_with_events(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    max_tokens: int,
    timeout: int,
    *,
    temperature: float | None = 0,
    is_remote: bool = False,
    cost_trackers: tuple[CostTracker, ...] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Retry transient cloud HTTP 5xx/429/network errors, returning (response, retry_events) without mutating response."""
    max_tries = 4 if is_remote else 1
    est_pt = estimate_messages_max_prompt_tokens(messages)
    attempt_failures: list[dict[str, Any]] = []
    last_exc: Exception | None = None
    for attempt in range(1, max_tries + 1):
        try:
            for ct in cost_trackers:
                ct.check_before_call(est_prompt_tokens=est_pt, max_output_tokens=max_tokens)
        except BudgetExceededError as exc:
            if attempt_failures:
                setattr(exc, "retry_events", list(attempt_failures))
            raise
        try:
            resp = models.chat(provider, messages, effort, max_tokens, timeout, temperature=temperature)
            return resp, attempt_failures
        except BudgetExceededError as exc:
            if attempt_failures:
                setattr(exc, "retry_events", list(attempt_failures))
            raise
        except (RuntimeError, OSError, TimeoutError) as exc:
            last_exc = exc
            msg = str(exc)
            uncertain_billing = isinstance(exc, TimeoutError) or any(
                tok in msg.lower() for tok in ("timed out", "timeout", "connection", "remote end closed")
            )
            reserve_usd = 0.0
            if uncertain_billing:
                for ct in cost_trackers:
                    r_val = ct.reserve_uncertain_failure(est_pt, max_tokens)
                    if r_val > reserve_usd:
                        reserve_usd = r_val
            else:
                for ct in cost_trackers:
                    ct.failed_calls += 1
            attempt_failures.append({
                "attempt": attempt,
                "error": f"{type(exc).__name__}: {exc}",
                "uncertain_billing": uncertain_billing,
                "est_prompt_tokens": est_pt,
                "max_output_tokens": max_tokens,
                "reserved_usd": round(reserve_usd, 6),
            })
            retryable = any(
                code in msg
                for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429", "timed out", "timeout", "Connection")
            )
            if attempt < max_tries and retryable:
                time.sleep(2 * attempt)
                continue
            setattr(exc, "retry_events", list(attempt_failures))
            raise
    raise last_exc  # pragma: no cover


def chat_resilient(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    max_tokens: int,
    timeout: int,
    *,
    temperature: float | None = 0,
    is_remote: bool = False,
    cost_trackers: tuple[CostTracker, ...] = (),
) -> dict[str, Any]:
    """Retry transient cloud HTTP 5xx/429/network errors with strict per-attempt budget checks."""
    resp, _ = chat_resilient_with_events(
        provider, messages, effort, max_tokens, timeout,
        temperature=temperature, is_remote=is_remote, cost_trackers=cost_trackers,
    )
    return resp


# ---------------------------------------------------------------------------
# Gate 0: CSV, schedule, problem packages, anti-leakage, starter-fail / ref-pass
# ---------------------------------------------------------------------------

def validate_csv_tables() -> dict[str, Any]:
    errors: list[str] = []
    tasks = load_tasks_csv()
    blocks = load_blocks_csv()

    if len(tasks) != 50:
        errors.append(f"tasks.csv 应包含 50 行，实际 {len(tasks)}")
    ids = [t["id"] for t in tasks]
    if len(set(ids)) != len(ids):
        errors.append("tasks.csv 存在重复 id")
    kinds = Counter(t["kind"] for t in tasks)
    for k in ("code", "fix", "review", "docs", "plan"):
        if kinds[k] != 10:
            errors.append(f"tasks.csv 类型 {k} 应为 10 题，实际 {kinds[k]}")
    cues = Counter(t["cue"] for t in tasks)
    if cues["explicit"] != 25 or cues["implicit"] != 25:
        errors.append(f"tasks.csv 显隐题应各 25 题，实际 {dict(cues)}")

    main_blocks = [b for b in blocks if b["stage"] == "main"]
    pilot_blocks = [b for b in blocks if b["stage"] == "pilot"]
    if len(pilot_blocks) != 2:
        errors.append(f"blocks.csv pilot 行数应为 2，实际 {len(pilot_blocks)}")
    if len(main_blocks) != 100:
        errors.append(f"blocks.csv main 行数应为 100，实际 {len(main_blocks)}")

    pos_counts = {g: Counter() for g in ("N", "C001", "C101", "C011", "C111")}
    for b in main_blocks:
        order = b["C_order"].split()
        if len(order) != 5 or set(order) != set(pos_counts.keys()):
            errors.append(f"blocks.csv 无效 C_order: {b['C_order']}")
            continue
        for pos, grp in enumerate(order, 1):
            pos_counts[grp][pos] += 1
    for grp, cnts in pos_counts.items():
        if any(cnts[p] != 20 for p in range(1, 6)):
            errors.append(f"blocks.csv C_order 位置不均衡: {grp}={dict(cnts)}")

    return {
        "ok": not errors,
        "tasks_count": len(tasks),
        "blocks_count": len(blocks),
        "tasks_sha256": sha256_file(TASKS_CSV)[:16],
        "blocks_sha256": sha256_file(BLOCKS_CSV)[:16],
        "errors": errors,
    }


def _validate_dag(modules: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    refs = [m.get("ref") for m in modules]
    if len(refs) != len(set(refs)):
        errors.append("modules 中存在重复 ref")
        return errors
    ref_set = set(refs)
    indeg = {r: 0 for r in refs}
    adj: dict[str, list[str]] = {r: [] for r in refs}
    for m in modules:
        r = m["ref"]
        for dep in m.get("depends_on") or []:
            if dep not in ref_set:
                errors.append(f"模块 {r} 依赖未知 ref: {dep}")
            elif dep == r:
                errors.append(f"模块 {r} 存在自依赖")
            else:
                adj[dep].append(r)
                indeg[r] += 1
    queue = [r for r in refs if indeg[r] == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(refs):
        errors.append("modules DAG 存在环")
    return errors


def _build_sanitized_subprocess_env(exec_tmp: Path) -> dict[str, str]:
    """Construct a minimal allowlist-only env for test subprocesses (never inherits host secrets)."""
    exec_tmp.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "PATH": str(Path(sys.executable).parent),
        "TEMP": str(exec_tmp),
        "TMP": str(exec_tmp),
        "TMPDIR": str(exec_tmp),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "NO_PROXY": "*",
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR", "OS"):
            val = os.environ.get(key)
            if val:
                env[key] = val
    else:
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
    return env


def check_sandbox_available(docker_image: str = "python:3.12-slim") -> tuple[bool, str]:
    """Verify whether a Docker container sandbox is reachable for isolating model-generated code."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False, "docker CLI 未安装或不在 PATH 中"
    try:
        info = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError as exc:
        return False, f"docker 探测失败: {exc}"
    if info.returncode != 0:
        err = (info.stderr or info.stdout or "").strip().splitlines()
        return False, f"docker daemon 不可用: {err[0] if err else info.returncode}"
    return True, f"docker:{info.stdout.strip()} image={docker_image}"


def _run_unittest_in_dir(
    work_dir: Path,
    test_subdir: str,
    timeout: int = 30,
    *,
    exec_mode: str = "trusted_repo",
    docker_image: str = "python:3.12-slim",
) -> dict[str, Any]:
    """Run unittest discovery with strict env scrubbing or container isolation."""
    if exec_mode == "export_only":
        raise ValueError("export_only 模式禁止自动执行模型代码")
    if exec_mode not in ("trusted_repo", "sandbox", "unsafe_host"):
        raise ValueError(f"不支持的执行模式: {exec_mode}")

    t0 = time.monotonic()
    if exec_mode == "sandbox":
        avail, reason = check_sandbox_available(docker_image)
        if not avail:
            raise SandboxUnavailableError(
                f"未检测到可用容器隔离环境（{reason}）；默认停止自动执行模型生成代码。"
                "请配置 Docker 沙箱，或使用 --exec-mode export-only 仅导出交付物供人工审查。"
            )
        docker_bin = shutil.which("docker") or "docker"
        cmd = [
            docker_bin, "run", "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=64",
            "--user=65534:65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "-v", f"{work_dir.resolve()}:/work:ro",
            "-w", "/work",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONNOUSERSITE=1",
            "-e", "PYTHONUTF8=1",
            "-e", "TMPDIR=/tmp",
            docker_image,
            "python", "-I", "-m", "unittest", "discover", "-s", test_subdir, "-t", "/work", "-v",
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="exp004_exec_tmp_") as exec_tmp_str:
            env = _build_sanitized_subprocess_env(Path(exec_tmp_str))
            cmd = [sys.executable, "-I", "-m", "unittest", "discover", "-s", test_subdir, "-t", ".", "-v"]
            res = subprocess.run(
                cmd,
                cwd=str(work_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )

    elapsed_ms = round((time.monotonic() - t0) * 1000)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    m = _UNITTEST_RAN_RE.search(combined)
    ran = int(m.group(1)) if m else 0
    failed_tests = [match.group(1).strip() for match in _UNITTEST_FAIL_RE.finditer(combined)]
    if exec_mode in ("sandbox", "unsafe_host") and ran == 0:
        raise SandboxExecutionError(
            f"评测未执行任何测试（exit={res.returncode}, ran=0）：{combined.strip()[:400]}"
        )
    return {
        "ok": res.returncode == 0 and ran > 0,
        "returncode": res.returncode,
        "ran": ran,
        "ms": elapsed_ms,
        "exec_mode": exec_mode,
        "failed_tests": failed_tests,
        "tail": combined.strip()[-1200:],
    }


def _guard_checkpoint_path(
    cp_file: Path | None,
    section_key: str,
    *,
    resume: bool,
    allow_shared_existing: bool = False,
) -> None:
    """Refuse overwriting an existing output/archive file unless --resume or sharing a brand-new run file."""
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


def _update_checkpoint_section(cp_file: Path, section_key: str, section_payload: dict[str, Any]) -> None:
    """Atomically update a single section inside a checkpoint JSON while preserving sibling sections."""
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
    _atomic_write_json(cp_file, doc)


def _validate_problem_ids(problem_ids: list[str]) -> list[str]:
    if not problem_ids:
        raise ValueError("题目列表不能为空")
    seen: set[str] = set()
    validated: list[str] = []
    for pid in problem_ids:
        p = pid.strip()
        if not p:
            raise ValueError("题目列表包含空题号")
        if p in seen:
            raise ValueError(f"题目列表存在重复题号: {p}")
        pdir = PROBLEMS_DIR / p
        if not (pdir / "manifest.json").is_file():
            raise ValueError(f"未知或无效题目 ID: {p}（缺少 {pdir / 'manifest.json'}）")
        seen.add(p)
        validated.append(p)
    return validated


def _compute_problem_digest(problem_id: str) -> dict[str, str]:
    pdir = PROBLEMS_DIR / problem_id
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"未知或无效题目 ID: {problem_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    h = hashlib.sha256()
    for rel_root in ("manifest.json", "starter", "public_tests", "hidden_tests"):
        target = pdir / rel_root
        if target.is_file():
            h.update(rel_root.encode("utf-8") + b"\0" + target.read_bytes() + b"\0")
        elif target.is_dir():
            for fp in sorted(target.rglob("*")):
                if fp.is_file() and "__pycache__" not in fp.parts and fp.suffix != ".pyc":
                    rel = fp.relative_to(pdir).as_posix()
                    h.update(rel.encode("utf-8") + b"\0" + fp.read_bytes() + b"\0")
    return {
        "version": str(manifest.get("problem_version", "1.0")),
        "digest": h.hexdigest()[:24],
    }


def _compute_probe_digest(probe: dict[str, Any]) -> str:
    payload = {
        "id": probe.get("id"),
        "kind": probe.get("kind"),
        "prompt": probe.get("prompt"),
        "v0": probe.get("v0"),
        "v1": probe.get("v1"),
    }
    return sha256_text(json.dumps(payload, sort_keys=True, ensure_ascii=False))[:24]


def _build_pricing_fingerprint(pricing: dict[str, Any] | None) -> dict[str, Any] | None:
    if not pricing:
        return None
    return {
        "model": pricing.get("model"),
        "source": pricing.get("source"),
        "peak_usd_per_1m": pricing.get("peak_usd_per_1m"),
        "offpeak_usd_per_1m": pricing.get("offpeak_usd_per_1m"),
    }


def _validate_resume_checkpoint(
    prev_block: dict[str, Any],
    expected_meta: dict[str, Any],
    cp_file: Path,
) -> None:
    meta = prev_block.get("checkpoint_meta")
    if not isinstance(meta, dict) or meta.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 缺少可验证的 {CHECKPOINT_SCHEMA_VERSION} 元数据（旧格式文件仅作只读归档，禁止直接续跑或覆盖）"
        )
    mismatches: list[str] = []
    for key, exp_val in expected_meta.items():
        got_val = meta.get(key)
        if got_val != exp_val:
            mismatches.append(f"{key}: checkpoint={got_val!r} != current={exp_val!r}")
    if mismatches:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 与当前实验配置不匹配，已拒绝续跑并保留原文件：" + "; ".join(mismatches[:6])
        )


def _check_leakage(starter_dir: Path, public_contract: str, oracle_text: str) -> list[str]:
    findings: list[str] = []
    for p in sorted(starter_dir.rglob("*.py")):
        txt = p.read_text(encoding="utf-8")
        for pat in _LEAK_PATTERNS:
            if pat.search(txt):
                findings.append(f"starter 泄漏标记 {pat.pattern} 出现在 {p.relative_to(starter_dir).as_posix()}")
        if oracle_text and len(oracle_text) >= 12 and oracle_text in txt:
            findings.append(f"starter 包含 verbatim oracle 文本: {p.relative_to(starter_dir).as_posix()}")
    for pat in _LEAK_PATTERNS:
        if pat.search(public_contract):
            findings.append(f"public_contract 包含泄漏标记 {pat.pattern}")
    if oracle_text and len(oracle_text) >= 12 and oracle_text in public_contract:
        findings.append("public_contract 包含 verbatim oracle 文本")
    return findings


def validate_problem_package(problem_dir: Path, task_row: dict[str, str] | None = None) -> dict[str, Any]:
    errors: list[str] = []
    manifest_path = problem_dir / "manifest.json"
    if not manifest_path.is_file():
        return {"id": problem_dir.name, "ok": False, "errors": ["缺少 manifest.json"]}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"id": problem_dir.name, "ok": False, "errors": [f"manifest.json 解析失败: {exc}"]}

    pid = manifest.get("id") or problem_dir.name
    pkg = manifest.get("package") or ""
    modules = manifest.get("modules") or []
    mod_count = manifest.get("module_count")

    if task_row is not None:
        if manifest.get("id") != task_row["id"]:
            errors.append(f"manifest.id={manifest.get('id')} != csv {task_row['id']}")
        if manifest.get("family") != task_row["family"]:
            errors.append(f"manifest.family={manifest.get('family')} != csv {task_row['family']}")
        if manifest.get("kind") != task_row["kind"]:
            errors.append(f"manifest.kind={manifest.get('kind')} != csv {task_row['kind']}")
        if manifest.get("cue") != task_row["cue"]:
            errors.append(f"manifest.cue={manifest.get('cue')} != csv {task_row['cue']}")
        if int(mod_count or 0) != int(task_row["modules"]):
            errors.append(f"manifest.module_count={mod_count} != csv {task_row['modules']}")
        if (manifest.get("prompt") or "").strip() != task_row["prompt"].strip():
            errors.append("manifest.prompt 与 tasks.csv 不一致")

    if len(modules) != mod_count:
        errors.append(f"modules 长度 {len(modules)} != module_count {mod_count}")
    errors.extend(_validate_dag(modules))

    starter_dir = problem_dir / "starter"
    ref_dir = problem_dir / "reference"
    pub_dir = problem_dir / "public_tests"
    hid_dir = problem_dir / "hidden_tests"
    for dname, dpath in (("starter", starter_dir), ("reference", ref_dir),
                         ("public_tests", pub_dir), ("hidden_tests", hid_dir)):
        if not dpath.is_dir():
            errors.append(f"缺少目录 {dname}/")

    if not errors:
        for m in modules:
            rel = m["file"]
            if not (starter_dir / rel).is_file():
                errors.append(f"starter 缺少模块文件: {rel}")
            if not (ref_dir / rel).is_file():
                errors.append(f"reference 缺少模块文件: {rel}")

        if pkg:
            starter_mods = [p for p in (starter_dir / pkg).glob("*.py") if p.name != "__init__.py"]
            ref_mods = [p for p in (ref_dir / pkg).glob("*.py") if p.name != "__init__.py"]
            if len(starter_mods) != mod_count:
                errors.append(f"starter/{pkg} 实现模块数 {len(starter_mods)} != {mod_count}")
            if len(ref_mods) != mod_count:
                errors.append(f"reference/{pkg} 实现模块数 {len(ref_mods)} != {mod_count}")

        oracle_text = (task_row or {}).get("oracle", "")
        errors.extend(_check_leakage(starter_dir, manifest.get("public_contract", ""), oracle_text))

    min_pub = int(manifest.get("min_public_tests", 3))
    min_hid = int(manifest.get("min_hidden_tests", 6))
    starter_hid = {"ok": None, "ran": 0}
    ref_pub = {"ok": None, "ran": 0}
    ref_hid = {"ok": None, "ran": 0}

    if not errors:
        with tempfile.TemporaryDirectory(prefix=f"exp004_g0_{pid}_") as tmp:
            tmp_path = Path(tmp)
            s_work = tmp_path / "starter_check"
            shutil.copytree(starter_dir, s_work)
            shutil.copytree(hid_dir, s_work / "hidden_tests")
            starter_hid = _run_unittest_in_dir(s_work, "hidden_tests")
            if starter_hid["ran"] < min_hid:
                errors.append(f"starter 隐藏测试发现数不足: {starter_hid['ran']} < {min_hid}")
            if starter_hid["returncode"] == 0:
                errors.append("starter 居然通过了 hidden_tests（测试未抓到缺失/缺陷！）")

            r_work = tmp_path / "ref_check"
            shutil.copytree(ref_dir, r_work)
            shutil.copytree(pub_dir, r_work / "public_tests")
            shutil.copytree(hid_dir, r_work / "hidden_tests")
            ref_pub = _run_unittest_in_dir(r_work, "public_tests")
            if not ref_pub["ok"] or ref_pub["ran"] < min_pub:
                errors.append(f"reference public_tests 未全通: ran={ref_pub['ran']} rc={ref_pub['returncode']}\n{ref_pub['tail']}")
            ref_hid = _run_unittest_in_dir(r_work, "hidden_tests")
            if not ref_hid["ok"] or ref_hid["ran"] < min_hid:
                errors.append(f"reference hidden_tests 未全通: ran={ref_hid['ran']} rc={ref_hid['returncode']}\n{ref_hid['tail']}")

    return {
        "id": pid,
        "family": manifest.get("family"),
        "kind": manifest.get("kind"),
        "module_count": mod_count,
        "package": pkg,
        "ok": not errors,
        "starter_hidden_ran": starter_hid["ran"],
        "starter_hidden_failed": (starter_hid.get("returncode") not in (None, 0)),
        "ref_public_ran": ref_pub["ran"],
        "ref_hidden_ran": ref_hid["ran"],
        "errors": errors,
    }


def run_gate0(problem_ids: list[str] | None = None) -> dict[str, Any]:
    csv_check = validate_csv_tables()
    tasks_by_id = {t["id"]: t for t in load_tasks_csv()}
    target_ids = problem_ids or [f"C{i:02d}" for i in range(1, 21)]
    results = []
    for pid in target_ids:
        pdir = PROBLEMS_DIR / pid
        results.append(validate_problem_package(pdir, tasks_by_id.get(pid)))
    offline_r = run_pilot_r_offline()
    all_ok = csv_check["ok"] and offline_r["ok"] and all(r["ok"] for r in results)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "timestamp": utc_now(),
        "git_sha": git_head_sha(),
        "ok": all_ok,
        "csv_check": csv_check,
        "offline_r_fingerprint_check": offline_r,
        "problems_total": len(results),
        "problems_passed": sum(1 for r in results if r["ok"]),
        "problems": results,
    }


# ---------------------------------------------------------------------------
# EXP-004-R: Offline Disk-Fingerprint Check & 4-Arm Pilot
# ---------------------------------------------------------------------------

def run_pilot_r_offline() -> dict[str, Any]:
    """Model-free verification that cache_manager invalidates stale artifacts
    when disk files mutate even if query key and context_hash stay unchanged.
    """
    tasks = [t for t in load_tasks_csv() if t["id"].startswith("R")]
    probes = list(PILOT_R_PROBES.values()) + tasks
    cases: list[dict[str, Any]] = []
    errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="exp004_r_offline_") as tmp:
        tmp_root = Path(tmp)
        db = sqlite3.connect(":memory:")
        cache_manager.init(db)

        for idx, probe in enumerate(probes, 1):
            pid = probe["id"]
            probe_dir = tmp_root / pid
            probe_dir.mkdir(parents=True, exist_ok=True)
            probe_file = probe_dir / "probe.py"
            v0_src = (probe.get("v0") or "").strip() + "\n"
            v1_src = (probe.get("v1") or "").strip() + "\n"
            probe_file.write_text(v0_src, encoding="utf-8")

            ctx_v0, _ = context_assembler.assemble_files(["probe.py"], base_dir=probe_dir)
            norm_ctx = cache_manager.normalize_context(ctx_v0)
            ctx_hash = cache_manager.context_hash(norm_ctx)
            task = {
                "id": idx,
                "project": f"exp004_r_offline_{pid}",
                "kind": probe["kind"],
                "prompt": probe["prompt"],
                "checks": "",
                "context": norm_ctx,
                "context_hash": ctx_hash,
                "read_files": json.dumps(["probe.py"]),
                "model": "offline-sim-model",
                "revision": "rev1",
                "output": f"VERIFIED_V0_ANSWER_FOR_{pid}",
                "no_cache": 0,
                "lab": 0,
                "parent": None,
            }
            key = cache_manager.store_artifact(db, task, base_dir=probe_dir)
            hit_unchanged = cache_manager.lookup_artifact(db, task, base_dir=probe_dir)

            probe_file.write_text(v1_src, encoding="utf-8")
            hit_after_mutation = cache_manager.lookup_artifact(db, task, base_dir=probe_dir)

            ok = bool(key) and (hit_unchanged is not None) and (hit_after_mutation is None)
            if not ok:
                errors.append(
                    f"{pid}: key={bool(key)} unchanged_hit={hit_unchanged is not None} "
                    f"stale_after_v1={hit_after_mutation is not None}"
                )
            cases.append({
                "id": pid,
                "kind": probe["kind"],
                "unchanged_hit": hit_unchanged is not None,
                "invalidated_on_v1": hit_after_mutation is None,
                "ok": ok,
            })
        db.close()

    return {
        "ok": not errors,
        "total_probes": len(cases),
        "passed_probes": sum(1 for c in cases if c["ok"]),
        "errors": errors,
        "cases": cases,
    }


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
) -> dict[str, Any]:
    """4-arm (R00/R01/R10/R11) read-only cache & invalidation pilot."""
    cp_file = Path(checkpoint_path) if checkpoint_path else None
    _guard_checkpoint_path(cp_file, "pilot_r", resume=resume, allow_shared_existing=_allow_shared_existing)

    provider = None
    judge_provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        provider, judge_provider, pricing, is_remote = resolve_experiment_endpoints(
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
        "pricing": _build_pricing_fingerprint(pricing),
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

    current_engine_meta = probe_local_engine_metadata(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        _check_resume_engine_compat(prev_r.get("run_meta") if isinstance(prev_r, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = _resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_r,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(arms_results),
        pending_keys=pending_r_keys,
        extra_meta={"r_max_tokens": r_max_tokens},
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
                cache_manager.init(db)

                steps_log: list[dict[str, Any]] = []
                arm_aborted = False
                for step_idx, ver in enumerate(versions):
                    step_t0 = time.monotonic()
                    is_changed = step_idx == 2
                    src = (probe.get(ver) or "").strip() + "\n"
                    probe_file.write_text(src, encoding="utf-8")
                    ctx, _ = context_assembler.assemble_files(["probe.py"], base_dir=arm_dir)
                    norm_ctx = cache_manager.normalize_context(ctx)
                    ctx_hash = cache_manager.context_hash(norm_ctx)

                    jev_ms = 0
                    if dry_run:
                        classified = probe["kind"] if jev_on else models.rule_kind(probe["prompt"])
                        cls_src = "jev_dry_run" if jev_on else "python_rules"
                    elif jev_on and judge_provider is not None:
                        t_j = time.monotonic()
                        try:
                            j_kind, j_conf, _ = models.decision(probe["prompt"], 5, judge_provider)
                            j_margin = models.pop_decision_margin()
                            jev_ms = round((time.monotonic() - t_j) * 1000)
                            if models.jev_accept(j_conf, j_margin):
                                classified = j_kind
                                cls_src = f"jev_sync({j_conf:.2f})" if j_conf is not None else "jev_sync"
                            else:
                                classified = models.rule_kind(probe["prompt"])
                                cls_src = f"python_rules_low_conf({j_conf})"
                        except Exception as exc:
                            jev_ms = round((time.monotonic() - t_j) * 1000)
                            classified = models.rule_kind(probe["prompt"])
                            cls_src = f"python_rules_fallback({type(exc).__name__})"
                    else:
                        classified = models.rule_kind(probe["prompt"])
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
                    hit = cache_manager.lookup_artifact(db, task_rec, base_dir=arm_dir) if art_on else None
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
                        msgs = cache_manager.compose_messages(task_rec, models.GUIDES, layered=True)
                        est_pt = estimate_messages_max_prompt_tokens(msgs)
                        try:
                            t0 = time.monotonic()
                            resp, retry_events = chat_resilient_with_events(
                                provider, msgs, "low", r_max_tokens, int(provider.get("timeout") or 120),
                                temperature=0, is_remote=is_remote, cost_trackers=(cost,),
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
                        cache_manager.store_artifact(db, task_rec, base_dir=arm_dir)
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
                    _update_checkpoint_section(cp_file, "pilot_r", _build_r_payload())
                if halted or stopped_by_budget:
                    break
            if halted or stopped_by_budget:
                break

    return _build_r_payload()


# ---------------------------------------------------------------------------
# EXP-004-K: Prefix Ordering (P0 vs P1) with Strict Missing-Value Preservation
# ---------------------------------------------------------------------------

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


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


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
) -> dict[str, Any]:
    cp_file = Path(checkpoint_path) if checkpoint_path else None
    _guard_checkpoint_path(cp_file, "pilot_k", resume=resume, allow_shared_existing=_allow_shared_existing)
    validated_pids = _validate_problem_ids(problem_ids)
    provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        provider, _, pricing, is_remote = resolve_experiment_endpoints(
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
        "pricing": _build_pricing_fingerprint(pricing),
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

    current_engine_meta = probe_local_engine_metadata(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        _check_resume_engine_compat(prev_k.get("run_meta") if isinstance(prev_k, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = _resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_k,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(arms_out),
        pending_keys=pending_k_keys,
        extra_meta={"k_max_tokens": k_cap},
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
                            resp, retry_events = chat_resilient_with_events(
                                provider, msgs, "low", k_cap, int(provider.get("timeout") or 120),
                                temperature=0, is_remote=is_remote, cost_trackers=(cost,),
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
                _update_checkpoint_section(cp_file, "pilot_k", _build_k_payload())
            if arm_aborted:
                break
        if stop_reason:
            break

    return _build_k_payload()


# ---------------------------------------------------------------------------
# EXP-004-J Classify: 50-Task Dual-Path Classification (Rules vs Sync Jev)
# ---------------------------------------------------------------------------

def run_pilot_j_classify(
    *,
    judge_id: str = "jev",
    dry_run: bool = False,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Zero-cloud-cost classification benchmark across all 50 tasks.csv prompts."""
    judge_provider = None
    if not dry_run:
        _, judge_provider, _, _ = resolve_experiment_endpoints(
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
                    j_kind, j_conf, _ = models.decision(prompt, 5, judge_provider)
                    j_margin = models.pop_decision_margin()
                    raw_pred, conf, margin = j_kind, j_conf, j_margin
                    if models.jev_accept(j_conf, j_margin):
                        pred = j_kind
                        adopted += 1
                        source = "jev_sync"
                    else:
                        pred = models.rule_kind(prompt)
                        fallbacks += 1
                        source = "fallback_low_conf"
                except Exception as exc:
                    pred = models.rule_kind(prompt)
                    fallbacks += 1
                    if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                        timeouts += 1
                    source = f"fallback_{type(exc).__name__}"
            elif use_jev and dry_run:
                pred = models.rule_kind(prompt)
                source = "jev_dry_run"
            else:
                pred = models.rule_kind(prompt)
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


# ---------------------------------------------------------------------------
# EXP-004-C & EXP-004-DS: Fair-Budget Delivery Harness
# ---------------------------------------------------------------------------

@dataclass
class TaskBudget:
    module_count: int
    max_single_output_tokens: int = 8192
    max_calls: int = field(init=False)
    max_output_tokens: int = field(init=False)
    max_wall_seconds: float = field(init=False)

    calls_used: int = 0
    output_tokens_used: int = 0
    wall_seconds_used: float = 0.0
    truncations: int = 0

    def __post_init__(self) -> None:
        m = max(1, int(self.module_count))
        self.max_calls = 2 * m
        self.max_output_tokens = 6144 * m
        self.max_wall_seconds = float(600 * m)

    @property
    def remaining_calls(self) -> int:
        return max(0, self.max_calls - self.calls_used)

    @property
    def remaining_output_tokens(self) -> int:
        return max(0, self.max_output_tokens - self.output_tokens_used)

    @property
    def remaining_wall_seconds(self) -> float:
        return max(0.0, self.max_wall_seconds - self.wall_seconds_used)

    @property
    def exhausted(self) -> bool:
        return (
            self.remaining_calls <= 0
            or self.remaining_output_tokens <= 0
            or self.remaining_wall_seconds <= 0.0
        )

    def next_cap(self) -> int:
        return min(self.max_single_output_tokens, self.remaining_output_tokens)

    def consume(self, *, completion_tokens: int, elapsed_s: float, finish_reason: str = "") -> None:
        self.calls_used += 1
        self.output_tokens_used += max(0, int(completion_tokens))
        self.wall_seconds_used += max(0.0, float(elapsed_s))
        if finish_reason == "length":
            self.truncations += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_calls": self.max_calls,
            "calls_used": self.calls_used,
            "max_output_tokens": self.max_output_tokens,
            "output_tokens_used": self.output_tokens_used,
            "max_single_output_tokens": self.max_single_output_tokens,
            "max_wall_seconds": self.max_wall_seconds,
            "wall_seconds_used": round(self.wall_seconds_used, 3),
            "truncations": self.truncations,
            "exhausted": self.exhausted,
        }


def extract_multifile_blocks(raw_output: str, allowed_files: set[str]) -> tuple[dict[str, str], list[str], bool]:
    """Parse one or more `### FILE: <relpath>` Python fenced blocks."""
    text = raw_output or ""
    matches = list(_FILE_HEADER_RE.finditer(text))
    if not matches:
        return {}, ["输出中未找到 `### FILE: <path>` 文件标记"], False

    parsed: dict[str, str] = {}
    errors: list[str] = []
    unclosed = False
    for idx, m in enumerate(matches):
        rel = m.group(1).strip().replace("\\", "/")
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        section = text[start:end]
        fence_open = re.search(r"```(?:python|py)?\s*\n", section)
        if not fence_open:
            errors.append(f"文件 {rel} 缺少 ```python 代码块")
            continue
        body_start = fence_open.end()
        fence_close = section.find("```", body_start)
        if fence_close == -1:
            unclosed = True
            errors.append(f"文件 {rel} 代码块未闭合（可能截断）")
            continue
        code = section[body_start:fence_close]
        if rel not in allowed_files:
            errors.append(f"越权写入未允许路径: {rel}")
            continue
        parsed[rel] = code.rstrip() + "\n"

    return parsed, errors, unclosed


def _apply_files_safely(work_dir: Path, files_map: dict[str, str]) -> list[str]:
    applied: list[str] = []
    root_resolved = work_dir.resolve()
    for rel, content in files_map.items():
        target = (work_dir / rel).resolve()
        if not str(target).startswith(str(root_resolved)):
            raise ValueError(f"非法路径穿越: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        applied.append(rel)
    return applied


def run_single_c_delivery(
    problem_id: str,
    arm: str,
    *,
    worker_id: str | None = None,
    judge_id: str | None = None,
    dry_run: bool = True,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    max_single_tokens: int | None = None,
    data_dir: str | Path | None = None,
    shared_cost: CostTracker | None = None,
    exec_mode: str = "sandbox",
    export_dir: str | Path | None = None,
    docker_image: str = "python:3.12-slim",
) -> dict[str, Any]:
    """Run one fair-budget delivery for EXP-004-C/L (N/C001/C101/C011/C111/L0/L1) or DS (D/W/G)."""
    if arm not in VALID_C_ARMS:
        raise ValueError(f"不支持的实验组 {arm}，可选：{', '.join(VALID_C_ARMS)}")
    if exec_mode not in ("sandbox", "export_only", "unsafe_host"):
        raise ValueError(f"不支持的执行模式 {exec_mode}，可选：sandbox, export_only, unsafe_host")

    _validate_problem_ids([problem_id])
    pdir = PROBLEMS_DIR / problem_id
    manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
    modules = manifest["modules"]
    mod_files = [m["file"] for m in modules]

    provider = None
    judge_provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        if exec_mode == "sandbox":
            avail, reason = check_sandbox_available(docker_image)
            if not avail:
                raise SandboxUnavailableError(
                    f"未检测到可用容器隔离环境（{reason}）；按默认安全策略停止自动执行模型生成代码。"
                    "请先配置容器沙箱，或使用 --exec-mode export-only 导出交付物供人工审查。"
                )
        need_judge = arm in ("C011", "C111")
        provider, judge_provider, pricing, is_remote = resolve_experiment_endpoints(
            worker_id=worker_id,
            judge_id=(judge_id or "jev") if need_judge else None,
            allow_remote=allow_remote,
            pricing_path=pricing_path,
            max_usd=max_usd,
            data_dir=data_dir,
        )

    single_cap = max_single_tokens or (16384 if is_remote else 8192)
    budget = TaskBudget(module_count=len(modules), max_single_output_tokens=single_cap)
    delivery_cost = CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)

    # Single initial classification locked for the whole task per EXP-004 protocol
    cls_source = "python_rules"
    if arm in ("C011", "C111") and not dry_run and judge_provider is not None:
        try:
            j_kind, j_conf, _ = models.decision(manifest["prompt"], 5, judge_provider)
            j_margin = models.pop_decision_margin()
            if models.jev_accept(j_conf, j_margin):
                classified_kind = j_kind
                cls_source = "jev_sync"
            else:
                classified_kind = models.rule_kind(manifest["prompt"])
                cls_source = "python_rules_low_conf"
        except Exception:
            classified_kind = models.rule_kind(manifest["prompt"])
            cls_source = "python_rules_fallback"
    else:
        classified_kind = models.rule_kind(manifest["prompt"])

    effort = "low" if classified_kind in ("code", "docs") else "medium"
    use_p1 = arm != "N"
    is_dag_arm = arm in ("C101", "C111", "W", "G", "L1")
    use_planner = arm == "G"

    base_rules = (
        "你是严谨的 Python 3.12 工程师。仅使用 Python 标准库。\n"
        "每次输出一个或多个完整模块文件，格式严格为：\n"
        "### FILE: <相对路径>\n```python\n<完整源码>\n```\n"
        "禁止修改任何测试文件；允许分批提交文件，每批提交后可查看公开测试反馈。"
    )
    contract_block = f"=== 公开接口契约 ({manifest['id']}) ===\n{manifest['public_contract']}"
    system_prompt = f"{base_rules}\n\n{contract_block}" if use_p1 else base_rules

    requests_log: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"exp004_c_{problem_id}_{arm}_") as tmp:
        work_dir = Path(tmp) / "repo"
        shutil.copytree(pdir / "starter", work_dir)
        shutil.copytree(pdir / "public_tests", work_dir / "public_tests")
        pub_sha_before = sha256_file(work_dir / "public_tests" / "test_public.py")

        if dry_run:
            initial_ctx, _ = context_assembler.assemble_files(mod_files, base_dir=work_dir, max_chars=24000)
            requests_log.append({
                "attempt": 1,
                "arm": arm,
                "role": "planner" if use_planner else ("worker" if is_dag_arm else "direct"),
                "step": "PLAN" if use_planner else ("M1" if is_dag_arm else "free"),
                "cap": budget.next_cap(),
                "system_hash": sha256_text(system_prompt)[:16],
                "context_chars": len(initial_ctx),
                "dry_run": True,
            })
            return {
                "problem": problem_id,
                "problem_version": manifest.get("problem_version", "1.0"),
                "arm": arm,
                "dry_run": True,
                "execution_mode": exec_mode,
                "classified_kind": classified_kind,
                "cls_source": cls_source,
                "effort": effort,
                "budget": budget.to_dict(),
                "cost": delivery_cost.to_dict(),
                "requests": requests_log,
            }

        delivery_t0 = time.monotonic()
        gpu_before = _safe_sample_gpu_telemetry() if not is_remote else None

        def _invoke(msgs: list[dict[str, str]], role: str, *, step: str | None = None) -> tuple[dict[str, Any], dict[str, Any], float]:
            cap = budget.next_cap()
            est_pt = estimate_messages_max_prompt_tokens(msgs)
            trackers = (shared_cost, delivery_cost) if shared_cost is not None else (delivery_cost,)
            timeout = min(int(provider.get("timeout") or 300), max(30, int(budget.remaining_wall_seconds) + 1))
            t0 = time.monotonic()
            try:
                resp, retry_events = chat_resilient_with_events(
                    provider, msgs, effort, cap, timeout,
                    temperature=0, is_remote=is_remote, cost_trackers=trackers,
                )
            except Exception as exc:
                failed_evs = getattr(exc, "retry_events", None) or []
                if failed_evs:
                    requests_log.append({
                        "attempt": budget.calls_used + 1,
                        "arm": arm,
                        "role": role,
                        **({"step": step} if step is not None else {}),
                        "cap": cap,
                        "dry_run": False,
                        "failed_only": True,
                        "retry_events": failed_evs,
                    })
                raise
            elapsed = time.monotonic() - t0
            usage = extract_strict_usage(resp)
            finish_reason = (resp["choices"][0].get("finish_reason") or "")
            comp_tok = int(usage["completion_tokens"] or 0)
            tok_per_s = round(comp_tok / elapsed, 2) if (elapsed > 0 and comp_tok > 0) else 0.0
            budget.consume(completion_tokens=comp_tok, elapsed_s=elapsed, finish_reason=finish_reason)
            step_cost = delivery_cost.record(usage, role=role, est_prompt_tokens=est_pt, max_output_tokens=cap)
            if shared_cost is not None:
                shared_cost.record(usage, role=role, est_prompt_tokens=est_pt, max_output_tokens=cap)
            # Log usage and retry reserves immediately on model return BEFORE optional GPU telemetry.
            req_entry: dict[str, Any] = {
                "attempt": budget.calls_used,
                "arm": arm,
                "role": role,
                **({"step": step} if step is not None else {}),
                "cap": cap,
                "finish_reason": finish_reason,
                "elapsed_s": round(elapsed, 3),
                "tok_per_s": tok_per_s,
                "dry_run": False,
                "eval_status": "pending",
                "retry_events": retry_events,
                **usage,
                **step_cost,
            }
            requests_log.append(req_entry)
            gpu_snap = _safe_sample_gpu_telemetry() if not is_remote else None
            if gpu_snap is not None:
                req_entry["gpu"] = gpu_snap
            return {
                "raw": (resp["choices"][0]["message"].get("content") or "").strip(),
                "finish_reason": finish_reason,
                "usage": usage,
                "cost": step_cost,
                "cap": cap,
            }, req_entry, elapsed

        try:
            plan_guidance = ""
            if use_planner and not budget.exhausted:
                init_ctx, _ = context_assembler.assemble_files(mod_files, base_dir=work_dir, max_chars=24000)
                plan_user = (
                    f"=== 初始源码快照 ===\n{init_ctx}\n\n"
                    f"=== 需求 ===\n{manifest['prompt']}\n"
                    f"请按以下固定模块顺序给出简洁施工核对清单（不要写完整代码，仅列各模块关键边界与不变量）：\n"
                    + "\n".join(f"- {m['ref']} ({m['file']}): {m['summary']}" for m in modules)
                )
                p_res, p_entry, _ = _invoke(
                    [{"role": "system", "content": system_prompt}, {"role": "user", "content": plan_user}],
                    role="planner",
                    step="PLAN",
                )
                plan_guidance = p_res["raw"][:2400]
                p_entry["eval_status"] = "planned"

            feedback = ""
            first_complete_passed: bool | None = None
            public_passed: bool | None = False if exec_mode != "export_only" else None

            if not is_dag_arm:
                allowed_set = set(mod_files)
                written_files: set[str] = set()
                while not budget.exhausted:
                    cur_ctx, _ = context_assembler.assemble_files(mod_files, base_dir=work_dir, max_chars=24000)
                    if use_p1:
                        user_msg = (
                            f"=== 当前工作区源码 ===\n{cur_ctx}\n\n"
                            f"=== 需求 ===\n{manifest['prompt']}\n"
                            f"可修改文件：{', '.join(mod_files)}（可一次提交全部或分批提交）。"
                        )
                    else:
                        user_msg = (
                            f"=== 需求 ===\n{manifest['prompt']}\n"
                            f"可修改文件：{', '.join(mod_files)}（可一次提交全部或分批提交）。\n\n"
                            f"{contract_block}\n\n=== 当前工作区源码 ===\n{cur_ctx}"
                        )
                    if feedback:
                        user_msg += f"\n\n=== 上轮公开检查反馈 ===\n{feedback[:3000]}"
                    res, req_entry, _ = _invoke(
                        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}],
                        role="direct",
                    )
                    parsed, parse_errs, unclosed = extract_multifile_blocks(res["raw"], allowed_set)
                    applied = _apply_files_safely(work_dir, parsed) if parsed else []
                    written_files.update(applied)
                    req_entry.update({
                        "applied_files": applied,
                        "parse_errors": parse_errs,
                        "unclosed": unclosed,
                    })
                    if exec_mode == "export_only":
                        req_entry.update({"public_ok": None, "public_ran": 0, "eval_status": "exported"})
                        break
                    pub_res = _run_unittest_in_dir(
                        work_dir, "public_tests", exec_mode=exec_mode, docker_image=docker_image,
                    )
                    req_entry.update({
                        "public_ok": pub_res["ok"],
                        "public_ran": pub_res["ran"],
                        "eval_status": "evaluated",
                    })
                    if (
                        first_complete_passed is None
                        and applied
                        and not unclosed
                        and not parse_errs
                        and (written_files >= allowed_set or pub_res["ok"])
                    ):
                        first_complete_passed = pub_res["ok"]
                    if pub_res["ok"]:
                        public_passed = True
                        break
                    feedback = "\n".join(parse_errs) + "\n" + pub_res["tail"]
            else:
                for mod_idx, mod in enumerate(modules):
                    if budget.exhausted:
                        break
                    mod_file = mod["file"]
                    allowed_set = {mod_file}
                    mod_feedback = ""
                    is_last = mod_idx == len(modules) - 1
                    max_mod_tries = 1 if exec_mode == "export_only" else (2 if not is_last else max(2, budget.remaining_calls))
                    for _ in range(max_mod_tries):
                        if budget.exhausted:
                            break
                        cur_ctx, _ = context_assembler.assemble_files(mod_files, base_dir=work_dir, max_chars=24000)
                        user_msg = (
                            f"=== 当前工作区源码 ===\n{cur_ctx}\n\n"
                            f"=== 需求 ===\n{manifest['prompt']}\n"
                            f"当前步骤 {mod['ref']}：仅实现/修复 `{mod_file}`（{mod['summary']}）。"
                        )
                        if plan_guidance:
                            user_msg += f"\n\n=== 规划核对清单 ===\n{plan_guidance}"
                        if mod_feedback:
                            user_msg += f"\n\n=== 上轮公开检查反馈 ===\n{mod_feedback[:3000]}"
                        res, req_entry, _ = _invoke(
                            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}],
                            role="worker",
                            step=mod["ref"],
                        )
                        parsed, parse_errs, unclosed = extract_multifile_blocks(res["raw"], allowed_set)
                        applied = _apply_files_safely(work_dir, parsed) if parsed else []
                        l1 = quality_gates.run_l1_gate(work_dir, write_files=[mod_file], changed_files=applied)
                        req_entry.update({
                            "applied_files": applied,
                            "parse_errors": parse_errs,
                            "unclosed": unclosed,
                            "l1_ok": l1["ok"],
                        })
                        if exec_mode == "export_only":
                            req_entry.update({"public_ok": None, "eval_status": "exported"})
                            break
                        pub_res = _run_unittest_in_dir(
                            work_dir, "public_tests", exec_mode=exec_mode, docker_image=docker_image,
                        )
                        req_entry.update({
                            "public_ok": pub_res["ok"],
                            "eval_status": "evaluated",
                        })
                        if applied and l1["ok"] and not unclosed and not parse_errs:
                            if is_last:
                                if first_complete_passed is None:
                                    first_complete_passed = pub_res["ok"]
                                if pub_res["ok"]:
                                    public_passed = True
                                    break
                            else:
                                public_passed = pub_res["ok"]
                                break
                        mod_feedback = "\n".join(parse_errs + (l1.get("errors") or [])) + "\n" + pub_res["tail"]

            def _summarize_telemetry() -> dict[str, Any]:
                gpu_after = _safe_sample_gpu_telemetry() if not is_remote else None
                snaps = [g for g in ([gpu_before] + [req.get("gpu") for req in requests_log] + [gpu_after]) if isinstance(g, dict)]
                vram_vals = [g["vram_used_mib"] for g in snaps if g.get("vram_used_mib") is not None]
                temp_vals = [g["temp_c"] for g in snaps if g.get("temp_c") is not None]
                pow_vals = [g["power_w"] for g in snaps if g.get("power_w") is not None]
                tot_comp = sum(int(req.get("completion_tokens") or 0) for req in requests_log if not req.get("failed_only"))
                tot_gen_s = sum(float(req.get("elapsed_s") or 0.0) for req in requests_log if not req.get("failed_only"))
                return {
                    "delivery_wall_s": round(time.monotonic() - delivery_t0, 3),
                    "avg_tok_per_s": round(tot_comp / tot_gen_s, 2) if (tot_gen_s > 0 and tot_comp > 0) else 0.0,
                    "truncation_count": budget.truncations,
                    "vram_peak_mib": max(vram_vals) if vram_vals else None,
                    "gpu_temp_peak_c": max(temp_vals) if temp_vals else None,
                    "gpu_power_peak_w": max(pow_vals) if pow_vals else None,
                    "gpu_before": gpu_before,
                    "gpu_after": gpu_after,
                }

            pub_intact = sha256_file(work_dir / "public_tests" / "test_public.py") == pub_sha_before
            if exec_mode == "export_only":
                exp_root = Path(export_dir) if export_dir else (ROOT / ".synapse" / "exp004_exports")
                run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                dest = exp_root / f"{run_stamp}_{problem_id}_{arm}"
                if dest.exists():
                    dest = exp_root / f"{run_stamp}_{os.urandom(3).hex()}_{problem_id}_{arm}"
                shutil.copytree(work_dir, dest)
                (dest / "review_manifest.json").write_text(
                    json.dumps({
                        "problem": problem_id,
                        "problem_version": manifest.get("problem_version", "1.0"),
                        "arm": arm,
                        "execution_mode": "export_only",
                        "public_tests_intact": pub_intact,
                        "note": "未自动执行模型生成代码；请在隔离容器或离线审查环境中手工复核并运行测试。",
                    }, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                return {
                    "problem": problem_id,
                    "problem_version": manifest.get("problem_version", "1.0"),
                    "arm": arm,
                    "dry_run": False,
                    "execution_mode": "export_only",
                    "exported_to": str(dest),
                    "model": (provider or {}).get("model"),
                    "classified_kind": classified_kind,
                    "cls_source": cls_source,
                    "effort": effort,
                    "public_passed": None,
                    "public_tests_intact": pub_intact,
                    "hidden_pass_all": None,
                    "hidden_ran": 0,
                    "hidden_returncode": None,
                    "hidden_failed_tests": [],
                    "hidden_tail": "",
                    "failure_reason": "export_only",
                    "first_complete_passed": None,
                    **_summarize_telemetry(),
                    "budget": budget.to_dict(),
                    "cost": delivery_cost.to_dict(),
                    "requests": requests_log,
                }

            shutil.copytree(pdir / "hidden_tests", work_dir / "hidden_tests")
            hid_res = _run_unittest_in_dir(
                work_dir, "hidden_tests", exec_mode=exec_mode, docker_image=docker_image,
            )
            hid_pass = hid_res["ok"] and pub_intact
            failure_reason = classify_delivery_failure(
                public_passed=public_passed,
                public_tests_intact=pub_intact,
                hidden_pass_all=hid_pass,
                budget=budget,
                requests_log=requests_log,
                exec_mode=exec_mode,
            )
            return {
                "problem": problem_id,
                "problem_version": manifest.get("problem_version", "1.0"),
                "arm": arm,
                "dry_run": False,
                "execution_mode": exec_mode,
                "model": (provider or {}).get("model"),
                "classified_kind": classified_kind,
                "cls_source": cls_source,
                "effort": effort,
                "public_passed": public_passed,
                "public_tests_intact": pub_intact,
                "hidden_pass_all": hid_pass,
                "hidden_ran": hid_res["ran"],
                "hidden_returncode": hid_res["returncode"],
                "hidden_failed_tests": hid_res.get("failed_tests") or [],
                "hidden_tail": "" if hid_res["ok"] else hid_res.get("tail", ""),
                "failure_reason": failure_reason,
                "first_complete_passed": first_complete_passed,
                **_summarize_telemetry(),
                "budget": budget.to_dict(),
                "cost": delivery_cost.to_dict(),
                "requests": requests_log,
            }
        except Exception as exc:
            setattr(exc, "partial_requests", list(requests_log))
            setattr(exc, "partial_cost", delivery_cost.to_dict())
            raise


def run_pilot_c(
    problem_ids: list[str],
    *,
    arms_pair: tuple[str, ...] = ("C001", "C101"),
    worker_id: str | None = None,
    judge_id: str | None = None,
    dry_run: bool = True,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    max_single_tokens: int | None = None,
    data_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    exp_name: str = "EXP-004-C",
    report_key: str = "pilot_c",
    exec_mode: str = "sandbox",
    export_dir: str | Path | None = None,
    docker_image: str = "python:3.12-slim",
    shared_cost: CostTracker | None = None,
    _allow_shared_existing: bool = False,
    _cost_pre_restored: bool = False,
    _validate_only: bool = False,
) -> dict[str, Any]:
    cp_file = Path(checkpoint_path) if checkpoint_path else None
    _guard_checkpoint_path(cp_file, report_key, resume=resume, allow_shared_existing=_allow_shared_existing)
    validated_pids = _validate_problem_ids(problem_ids)
    if not arms_pair:
        raise ValueError("实验组列表不能为空")
    if len(set(arms_pair)) != len(arms_pair):
        raise ValueError(f"实验组列表存在重复项: {arms_pair}")
    for arm in arms_pair:
        if arm not in VALID_C_ARMS:
            raise ValueError(f"不支持的实验组 {arm}，可选：{', '.join(VALID_C_ARMS)}")
    if exec_mode not in ("sandbox", "export_only", "unsafe_host"):
        raise ValueError(f"不支持的执行模式 {exec_mode}，可选：sandbox, export_only, unsafe_host")

    provider = None
    judge_provider = None
    pricing = None
    is_remote = False
    if not dry_run:
        if exec_mode == "sandbox":
            avail, reason = check_sandbox_available(docker_image)
            if not avail:
                raise SandboxUnavailableError(
                    f"未检测到可用容器隔离环境（{reason}）；按默认安全策略停止自动执行模型生成代码。"
                    "请先配置容器沙箱，或使用 --exec-mode export-only 导出交付物供人工审查。"
                )
        need_judge = any(a in ("C011", "C111") for a in arms_pair)
        provider, judge_provider, pricing, is_remote = resolve_experiment_endpoints(
            worker_id=worker_id,
            judge_id=(judge_id or "jev") if need_judge else None,
            allow_remote=allow_remote,
            pricing_path=pricing_path,
            max_usd=max_usd,
            data_dir=data_dir,
        )

    effective_single_cap = max_single_tokens or (16384 if is_remote else 8192)
    cost = shared_cost if shared_cost is not None else CostTracker(pricing=pricing, max_usd=max_usd, is_remote=is_remote)

    sched_by_fam = {b["family"]: b for b in round1_family_schedule()}
    tasks_by_id = {t["id"]: t for t in load_tasks_csv()}
    planned_schedule: list[dict[str, Any]] = []
    expected_keys: list[tuple[str, str]] = []
    for idx, pid in enumerate(validated_pids):
        fam = (tasks_by_id.get(pid) or {}).get("family", "")
        if set(arms_pair) == {"D", "W", "G"} and fam in sched_by_fam and sched_by_fam[fam].get("DS_optional"):
            order = sched_by_fam[fam]["DS_optional"].split()
        else:
            order = list(arms_pair) if idx % 2 == 0 else list(reversed(arms_pair))
        planned_schedule.append({"problem": pid, "order": list(order)})
        for arm in order:
            expected_keys.append((pid, arm))

    checkpoint_meta = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "experiment": exp_name,
        "report_key": report_key,
        "protocol_version": PROTOCOL_VERSION,
        "dry_run": bool(dry_run),
        "is_remote": bool(is_remote),
        "model": (provider or {}).get("model") if not dry_run else "dry-run",
        "model_revision": str((provider or {}).get("revision") or "") if not dry_run else "dry-run",
        "judge_model": (judge_provider or {}).get("model") if (judge_provider and not dry_run) else None,
        "exec_mode": exec_mode,
        "arms": list(arms_pair),
        "items": validated_pids,
        "item_digests": {pid: _compute_problem_digest(pid) for pid in validated_pids},
        "schedule_digest": sha256_text(json.dumps(planned_schedule, sort_keys=True, ensure_ascii=False))[:24],
        "budget_config": {
            "max_single_output_tokens": effective_single_cap,
            "calls_per_module": 2,
            "output_tokens_per_module": 6144,
            "wall_seconds_per_module": 600,
        },
        "pricing": _build_pricing_fingerprint(pricing),
    }

    deliveries: list[dict[str, Any]] = []
    aborted_deliveries: list[dict[str, Any]] = []
    done_keys: set[tuple[str, str]] = set()
    resumed_from_existing = False
    prev_block: dict[str, Any] | None = None
    if resume and cp_file and cp_file.is_file():
        prev = json.loads(cp_file.read_text(encoding="utf-8"))
        prev_block = prev.get(report_key, prev) if isinstance(prev, dict) else {}
        _validate_resume_checkpoint(prev_block, checkpoint_meta, cp_file)
        resumed_from_existing = True
        seen_resumed: set[tuple[str, str]] = set()
        expected_key_set = set(expected_keys)
        required_delivery_fields = ("problem", "arm", "problem_version", "dry_run", "execution_mode", "budget", "cost", "requests")
        for d in (prev_block.get("deliveries") or []):
            if d.get("stopped_by_budget") or d.get("error"):
                # Historical aborted entry kept for cost accounting only, not marked completed.
                aborted_deliveries.append(d)
                if not _cost_pre_restored:
                    for req in (d.get("requests") or []):
                        if not req.get("dry_run") and not dry_run:
                            cost.restore_record(req, role=req.get("role") or "worker", require_usage=bool(is_remote))
                continue
            missing_fields = [f for f in required_delivery_fields if f not in d]
            if missing_fields:
                raise ResumeMismatchError(f"检查点 {cp_file} 交付记录缺少必需字段 {missing_fields}")
            key = (d["problem"], d["arm"])
            if key not in expected_key_set:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含当前排程之外的交付记录: {key}")
            if key in seen_resumed:
                raise ResumeMismatchError(f"检查点 {cp_file} 包含重复交付记录: {key}")
            if bool(d.get("dry_run")) != bool(dry_run):
                raise ResumeMismatchError(f"检查点 {cp_file} 内部交付 dry_run 状态不一致: {key}")
            if d.get("execution_mode") != exec_mode:
                raise ResumeMismatchError(f"检查点 {cp_file} 内部交付 execution_mode 不一致: {key}")
            if not dry_run and exec_mode != "export_only":
                if not isinstance(d.get("hidden_pass_all"), bool) or not isinstance(d.get("hidden_ran"), int) or d["hidden_ran"] <= 0:
                    raise ResumeMismatchError(f"检查点 {cp_file} 交付 {key} 缺少有效隐藏测试结果（hidden_ran={d.get('hidden_ran')!r}）")
            seen_resumed.add(key)
            deliveries.append(d)
            if not _cost_pre_restored:
                for req in (d.get("requests") or []):
                    if not req.get("dry_run") and not dry_run:
                        cost.restore_record(req, role=req.get("role") or "worker", require_usage=bool(is_remote))
        for ad in (prev_block.get("aborted_deliveries") or []):
            aborted_deliveries.append(ad)
            if not _cost_pre_restored:
                for req in (ad.get("requests") or []):
                    if not req.get("dry_run") and not dry_run:
                        cost.restore_record(req, role=req.get("role") or "worker", require_usage=bool(is_remote))
        done_keys = seen_resumed

    pending_c_keys = [k for k in expected_keys if k not in done_keys]
    if resumed_from_existing and not pending_c_keys:
        if _validate_only:
            return {}
        return copy.deepcopy(prev_block)

    current_engine_meta = probe_local_engine_metadata(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        _check_resume_engine_compat(prev_block.get("run_meta") if isinstance(prev_block, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = _resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_block,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(deliveries),
        pending_keys=pending_c_keys,
        extra_meta={"single_output_cap": effective_single_cap},
    )

    stopped_by_budget = False
    stopped_by_sandbox = False
    infra_errors: list[str] = []
    total_planned = len(expected_keys)

    def _build_c_payload() -> dict[str, Any]:
        counts = Counter((d["problem"], d["arm"]) for d in deliveries if not d.get("error") and not d.get("stopped_by_budget"))
        dup_items = [list(k) for k, c in counts.items() if c > 1]
        missing_items = [list(k) for k in expected_keys if k not in counts]
        ok = (not stopped_by_budget) and (not stopped_by_sandbox) and (not infra_errors) and (not dup_items) and (not missing_items)
        return {
            "experiment": exp_name,
            "protocol_version": PROTOCOL_VERSION,
            "checkpoint_meta": checkpoint_meta,
            "run_meta": run_meta,
            "resume_runs": resume_runs,
            "timestamp": base_timestamp if (resumed_from_existing and resume_record is None and base_timestamp) else utc_now(),
            "dry_run": dry_run,
            "execution_mode": exec_mode,
            "ok": ok,
            "stopped_by_budget": stopped_by_budget,
            "infra_errors": infra_errors,
            "missing_deliveries": missing_items,
            "duplicate_deliveries": dup_items,
            "total_cost": cost.to_dict(),
            "deliveries": deliveries,
            "aborted_deliveries": aborted_deliveries,
        }

    for idx, pid in enumerate(validated_pids):
        order = planned_schedule[idx]["order"]
        for arm in order:
            if (pid, arm) in done_keys:
                continue
            try:
                res = run_single_c_delivery(
                    pid, arm,
                    worker_id=worker_id, judge_id=judge_id, dry_run=dry_run,
                    allow_remote=allow_remote, pricing_path=pricing_path,
                    max_usd=max_usd, max_single_tokens=max_single_tokens,
                    data_dir=data_dir, shared_cost=cost,
                    exec_mode=exec_mode, export_dir=export_dir, docker_image=docker_image,
                )
                deliveries.append(res)
                done_keys.add((pid, arm))
                if resume_record is not None:
                    resume_record["added_keys"].append([pid, arm])
                    resume_record["added_count"] = len(resume_record["added_keys"])
                if not dry_run:
                    vram_str = f" vram={res.get('vram_peak_mib')}MiB" if res.get("vram_peak_mib") is not None else ""
                    temp_str = f" temp={res.get('gpu_temp_peak_c')}C" if res.get("gpu_temp_peak_c") is not None else ""
                    print(
                        f"[{exp_name} {len(deliveries)}/{total_planned}] {pid} {arm} | "
                        f"hidden={res.get('hidden_pass_all')} ({res.get('hidden_ran')}) "
                        f"pub={res.get('public_passed')} reason={res.get('failure_reason')} "
                        f"calls={res['budget']['calls_used']} tok={res['budget']['output_tokens_used']} "
                        f"trunc={res.get('truncation_count')} wall={res.get('delivery_wall_s')}s "
                        f"tps={res.get('avg_tok_per_s')}{vram_str}{temp_str} "
                        f"cost=${res['cost']['peak_usd']} cum=${cost.peak_usd:.4f}",
                        file=sys.stderr, flush=True,
                    )
            except BudgetExceededError as exc:
                stopped_by_budget = True
                if resume_record is not None:
                    resume_record["aborted_keys"].append([pid, arm])
                aborted_deliveries.append({
                    "problem": pid,
                    "arm": arm,
                    "stopped_by_budget": True,
                    "error": str(exc),
                    "requests": getattr(exc, "partial_requests", []),
                    "cost": getattr(exc, "partial_cost", None),
                })
                if cp_file:
                    _update_checkpoint_section(cp_file, report_key, _build_c_payload())
                break
            except SandboxUnavailableError as exc:
                stopped_by_sandbox = True
                if resume_record is not None:
                    resume_record["aborted_keys"].append([pid, arm])
                err_msg = f"{pid}/{arm}: {type(exc).__name__}: {exc}"
                infra_errors.append(err_msg)
                aborted_deliveries.append({
                    "problem": pid,
                    "arm": arm,
                    "sandbox_error": True,
                    "error": f"{type(exc).__name__}: {exc}",
                    "requests": getattr(exc, "partial_requests", []),
                    "cost": getattr(exc, "partial_cost", None),
                })
                if cp_file:
                    _update_checkpoint_section(cp_file, report_key, _build_c_payload())
                break
            except Exception as exc:
                if resume_record is not None:
                    resume_record["aborted_keys"].append([pid, arm])
                err_msg = f"{pid}/{arm}: {type(exc).__name__}: {exc}"
                infra_errors.append(err_msg)
                aborted_deliveries.append({
                    "problem": pid,
                    "arm": arm,
                    "error": f"{type(exc).__name__}: {exc}",
                    "requests": getattr(exc, "partial_requests", []),
                    "cost": getattr(exc, "partial_cost", None),
                })
                if not dry_run:
                    print(f"[{exp_name}] ERROR {err_msg}", file=sys.stderr, flush=True)
            if cp_file:
                _update_checkpoint_section(cp_file, report_key, _build_c_payload())
        if stopped_by_budget or stopped_by_sandbox:
            break
    if cp_file and not cp_file.is_file():
        _update_checkpoint_section(cp_file, report_key, _build_c_payload())
    return _build_c_payload()


def run_pilot_ds(
    problem_ids: list[str],
    *,
    worker_id: str | None = None,
    dry_run: bool = True,
    allow_remote: bool = False,
    pricing_path: str | Path | None = None,
    max_usd: float = 0.0,
    max_single_tokens: int | None = None,
    data_dir: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    resume: bool = False,
    exec_mode: str = "sandbox",
    export_dir: str | Path | None = None,
    docker_image: str = "python:3.12-slim",
    shared_cost: CostTracker | None = None,
    _allow_shared_existing: bool = False,
    _cost_pre_restored: bool = False,
    _validate_only: bool = False,
) -> dict[str, Any]:
    return run_pilot_c(
        problem_ids,
        arms_pair=("D", "W", "G"),
        worker_id=worker_id,
        dry_run=dry_run,
        allow_remote=allow_remote,
        pricing_path=pricing_path,
        max_usd=max_usd,
        max_single_tokens=max_single_tokens,
        data_dir=data_dir,
        checkpoint_path=checkpoint_path,
        resume=resume,
        exp_name="EXP-004-DS",
        report_key="pilot_ds",
        exec_mode=exec_mode,
        export_dir=export_dir,
        docker_image=docker_image,
        shared_cost=shared_cost,
        _allow_shared_existing=_allow_shared_existing,
        _cost_pre_restored=_cost_pre_restored,
        _validate_only=_validate_only,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synapse EXP-004 Gate-0 验证与本机/云端试点脚手架")
    parser.add_argument("--gate0", action="store_true", help="运行 Gate 0：校验 CSV、全部 C01-C20 题库包与无模型指纹失效测试")
    parser.add_argument("--pilot-r-offline", action="store_true", help="运行无模型 EXP-004-R 磁盘指纹失效测试")
    parser.add_argument("--pilot-r", action="store_true", help="运行 EXP-004-R 四组 (R00/R01/R10/R11) 试点（默认 --dry-run）")
    parser.add_argument("--pilot-k", action="store_true", help="运行 EXP-004-K 前缀对比试点（默认 --dry-run）")
    parser.add_argument("--pilot-c", action="store_true", help="运行 EXP-004-C (C001 vs C101) 同预算试点（默认 --dry-run）")
    parser.add_argument("--pilot-ds", action="store_true", help="运行 EXP-004-DS (D/W/G) 云端成本对照（默认 --dry-run）")
    parser.add_argument("--pilot-j-classify", action="store_true", help="运行 EXP-004-J 50 题免费双路分类评测（规则 vs 本机 Jev）")
    parser.add_argument("--problems", default="", help="逗号分隔编码题号（如 C01,C11）")
    parser.add_argument("--probes", default="", help="逗号分隔只读探针（如 LOG,FLOW 或 R01,R02）")
    parser.add_argument("--arms", default="C001,C101", help="EXP-004-C 实验组列表（默认 C001,C101）")
    parser.add_argument("--exp-name", default="", help="可选：覆盖 --pilot-c 实验名称（如 EXP-004-L）")
    parser.add_argument("--worker", default="local", help="生成 Worker ID（本机或云端端点 ID）")
    parser.add_argument("--judge", default="jev", help="本机回环决策端点 ID（默认 jev）")
    parser.add_argument("--data-dir", default="", help="可选：覆盖 Synapse 数据目录（在 worktree 中指向主仓 .synapse）")
    parser.add_argument("--live", action="store_true", help="实际调用模型（不加则纯离线 dry-run）")
    parser.add_argument("--allow-remote", action="store_true", help="允许调用非回环云端 Worker（须同时指定 --pricing 与 --max-usd）")
    parser.add_argument("--pricing", default="", help="与所选模型匹配的计价 JSON 文件路径")
    parser.add_argument("--max-usd", type=float, default=0.0, help="远端调用硬性美元上限（默认 0.0 禁止付费调用）")
    parser.add_argument("--max-single-tokens", type=int, default=0, help="可选：覆盖单次最大输出 token 上限")
    parser.add_argument("--exec-mode", choices=("sandbox", "export_only", "unsafe_host"), default="sandbox", help="模型生成代码执行边界：默认 sandbox（无容器隔离时停止自动执行），或 export_only 仅导出审查")
    parser.add_argument("--allow-unsafe-host-exec", action="store_true", help="显式确认在无容器隔离的宿主机上执行模型代码（仅限 --exec-mode unsafe_host）")
    parser.add_argument("--export-dir", default="", help="export_only 模式交付物导出目录")
    parser.add_argument("--docker-image", default="python:3.12-slim", help="sandbox 模式容器镜像（默认 python:3.12-slim）")
    parser.add_argument("--use-round1-order", action="store_true", help="按 blocks.csv 第 1 轮随机化题族顺序运行全部 20 题")
    parser.add_argument("--resume", action="store_true", help="从 --out 指定的检查点文件断点续跑")
    parser.add_argument("--out", default="", help="可选：将 JSON 结果写入指定文件（同时作为断点续跑检查点）")
    args = parser.parse_args(argv)

    if args.exec_mode == "unsafe_host" and args.live and not args.allow_unsafe_host_exec:
        print("错误：--exec-mode unsafe_host 在 --live 下必须同时显式传入 --allow-unsafe-host-exec", file=sys.stderr)
        return 2

    if args.use_round1_order:
        r1 = round1_family_schedule()
        c_by_fam = {t["family"]: t["id"] for t in load_tasks_csv() if t["id"].startswith("C")}
        r_by_fam = {t["family"]: t["id"] for t in load_tasks_csv() if t["id"].startswith("R")}
        pids = [c_by_fam[row["family"]] for row in r1 if row["family"] in c_by_fam]
        probe_ids = [r_by_fam[row["family"]] for row in r1 if row["family"] in r_by_fam]
    else:
        pids = [p.strip() for p in args.problems.split(",") if p.strip()] or None
        probe_ids = [p.strip() for p in args.probes.split(",") if p.strip()] or None
    arms_tuple = tuple(a.strip() for a in args.arms.split(",") if a.strip()) or ("C001", "C101")
    data_dir = args.data_dir.strip() or None
    pricing_path = args.pricing.strip() or None
    single_cap = args.max_single_tokens if args.max_single_tokens > 0 else None
    cp_path = args.out.strip() or None
    export_dir = args.export_dir.strip() or None

    report: dict[str, Any] = {}
    any_flag = any((args.gate0, args.pilot_r_offline, args.pilot_r, args.pilot_k, args.pilot_c, args.pilot_ds, args.pilot_j_classify))
    requested_sections = [
        name for flag, name in (
            (args.pilot_r, "pilot_r"),
            (args.pilot_k, "pilot_k"),
            (args.pilot_c, "pilot_c"),
            (args.pilot_ds, "pilot_ds"),
        ) if flag
    ]
    multi_paid_flags = len(requested_sections)
    shared_cost: CostTracker | None = None

    try:
        if cp_path and not args.resume and Path(cp_path).exists():
            raise ResumeMismatchError(
                f"输出文件 {cp_path} 已存在；未指定 --resume 禁止覆盖既有结果或旧归档。请更换 --out 路径或显式传入 --resume。"
            )
        shared_remote = False
        if args.live and multi_paid_flags > 1:
            _, _, shared_pricing, shared_remote = resolve_experiment_endpoints(
                worker_id=args.worker,
                allow_remote=args.allow_remote,
                pricing_path=pricing_path,
                max_usd=args.max_usd,
                data_dir=data_dir,
            )
            shared_cost = CostTracker(pricing=shared_pricing, max_usd=args.max_usd, is_remote=shared_remote)
        # Run the same validation and cost restoration as single-section resume
        # before allowing any section to issue a request or update the file.
        combined_resume = bool(args.resume and multi_paid_flags > 1 and cp_path and Path(cp_path).is_file())
        if combined_resume:
            doc = json.loads(Path(cp_path).read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or any(k not in doc for k in requested_sections):
                raise ResumeMismatchError("联合检查点缺少请求的子实验，已拒绝续跑并保留原文件")

        if args.gate0 or not any_flag:
            report["gate0"] = run_gate0(pids)
        if args.pilot_r_offline:
            report["pilot_r_offline"] = run_pilot_r_offline()

        common = dict(
            worker_id=args.worker, dry_run=not args.live, allow_remote=args.allow_remote,
            pricing_path=pricing_path, max_usd=args.max_usd, data_dir=data_dir,
            checkpoint_path=cp_path, resume=args.resume, shared_cost=shared_cost,
            _allow_shared_existing=multi_paid_flags > 1 and not args.resume,
        )
        delivery_options = dict(
            max_single_tokens=single_cap, exec_mode=args.exec_mode, export_dir=export_dir,
            docker_image=args.docker_image,
        )
        c_exp_name = args.exp_name.strip() or "EXP-004-C"
        pilots = {
            "pilot_r": (run_pilot_r, probe_ids, dict(judge_id=args.judge)),
            "pilot_k": (run_pilot_k, pids or ["C01", "C02"], {}),
            "pilot_c": (run_pilot_c, pids or ["C01", "C11"],
                        dict(delivery_options, arms_pair=arms_tuple, judge_id=args.judge, exp_name=c_exp_name)),
            "pilot_ds": (run_pilot_ds, pids or ["C01", "C11"], delivery_options),
        }
        if combined_resume:
            for key in requested_sections:
                runner, items, options = pilots[key]
                runner(items, **common, **options, _validate_only=True)
        for key in requested_sections:
            runner, items, options = pilots[key]
            report[key] = runner(items, **common, **options, _cost_pre_restored=combined_resume)
        if args.pilot_j_classify:
            report["pilot_j_classify"] = run_pilot_j_classify(
                judge_id=args.judge, dry_run=not args.live, data_dir=data_dir,
            )
    except (ResumeMismatchError, SandboxUnavailableError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        for sec_k, sec_v in report.items():
            _update_checkpoint_section(out_path, sec_k, sec_v)
    print(text)

    ok = True
    for key in ("gate0", "pilot_r_offline", "pilot_r", "pilot_k", "pilot_c", "pilot_ds", "pilot_j_classify"):
        if key in report:
            ok = ok and bool(report[key].get("ok", False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
