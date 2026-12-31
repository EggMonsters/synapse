"""EXP-004-C and EXP-004-DS fair-budget delivery harnesses and multi-file parser."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import experiments.common.checkpoint as checkpoint_mod
import experiments.common.cost_tracker as cost_tracker_mod
import experiments.common.endpoints as endpoints_mod
import experiments.common.pricing as pricing_mod
import experiments.common.sandbox as sandbox_mod
import experiments.common.telemetry_hw as telemetry_hw
import synapse_core.context.assembler as context_assembler
import synapse_core.providers.adapter as adapter_mod
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.rules as rules_mod
import synapse_core.verification.gates as quality_gates
from experiments.common.checkpoint import ResumeMismatchError, sha256_file, sha256_text, utc_now
from experiments.common.cost_tracker import BudgetExceededError, CostTracker, estimate_messages_max_prompt_tokens
from experiments.common.sandbox import SandboxUnavailableError
from experiments.exp004.gate0 import (
    CHECKPOINT_SCHEMA_VERSION,
    PROBLEMS_DIR,
    PROTOCOL_VERSION,
    ROOT,
    VALID_C_ARMS,
    _FILE_HEADER_RE,
    _compute_problem_digest,
    _run_unittest_in_dir,
    _validate_problem_ids,
    _validate_resume_checkpoint,
    load_tasks_csv,
)
from experiments.exp004.pilots_krj import extract_strict_usage, round1_family_schedule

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
    _hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one fair-budget delivery for EXP-004-C/L (N/C001/C101/C011/C111/L0/L1) or DS (D/W/G)."""
    h = _hooks or {}
    check_sandbox = h.get("check_sandbox_available", sandbox_mod.check_sandbox_available)
    run_unittest = h.get("_run_unittest_in_dir", _run_unittest_in_dir)
    resolve_ep = h.get("resolve_experiment_endpoints", endpoints_mod.resolve_experiment_endpoints)
    chat_fn = h.get("chat_fn", adapter_mod.chat)
    sleep_fn = h.get("sleep_fn", time.sleep)
    decision_fn = h.get("decision_fn", judge_mod.decision)
    pop_margin_fn = h.get("pop_decision_margin_fn", judge_mod.pop_decision_margin)
    jev_accept_fn = h.get("jev_accept_fn", judge_mod.jev_accept)
    rule_kind_fn = h.get("rule_kind_fn", rules_mod.rule_kind)
    gpu_sampler = h.get("sample_gpu_telemetry", telemetry_hw.sample_gpu_telemetry)
    safe_gpu = lambda: telemetry_hw.safe_sample_gpu_telemetry(gpu_sampler)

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
            avail, reason = check_sandbox(docker_image)
            if not avail:
                raise SandboxUnavailableError(
                    f"未检测到可用容器隔离环境（{reason}）；按默认安全策略停止自动执行模型生成代码。"
                    "请先配置容器沙箱，或使用 --exec-mode export-only 导出交付物供人工审查。"
                )
        need_judge = arm in ("C011", "C111")
        provider, judge_provider, pricing, is_remote = resolve_ep(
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
            j_kind, j_conf, _ = decision_fn(manifest["prompt"], 5, judge_provider)
            j_margin = pop_margin_fn()
            if jev_accept_fn(j_conf, j_margin):
                classified_kind = j_kind
                cls_source = "jev_sync"
            else:
                classified_kind = rule_kind_fn(manifest["prompt"])
                cls_source = "python_rules_low_conf"
        except Exception:
            classified_kind = rule_kind_fn(manifest["prompt"])
            cls_source = "python_rules_fallback"
    else:
        classified_kind = rule_kind_fn(manifest["prompt"])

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
        gpu_before = safe_gpu() if not is_remote else None

        def _invoke(msgs: list[dict[str, str]], role: str, *, step: str | None = None) -> tuple[dict[str, Any], dict[str, Any], float]:
            cap = budget.next_cap()
            est_pt = estimate_messages_max_prompt_tokens(msgs)
            trackers = (shared_cost, delivery_cost) if shared_cost is not None else (delivery_cost,)
            timeout = min(int(provider.get("timeout") or 300), max(30, int(budget.remaining_wall_seconds) + 1))
            t0 = time.monotonic()
            try:
                resp, retry_events = cost_tracker_mod.chat_resilient_with_events(
                    provider, msgs, effort, cap, timeout,
                    temperature=0, is_remote=is_remote, cost_trackers=trackers,
                    chat_fn=chat_fn, sleep_fn=sleep_fn,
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
            gpu_snap = safe_gpu() if not is_remote else None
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
                    pub_res = run_unittest(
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
                        pub_res = run_unittest(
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
                gpu_after = safe_gpu() if not is_remote else None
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
            hid_res = run_unittest(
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
    _hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    h = _hooks or {}
    check_sandbox = h.get("check_sandbox_available", sandbox_mod.check_sandbox_available)
    resolve_ep = h.get("resolve_experiment_endpoints", endpoints_mod.resolve_experiment_endpoints)
    probe_engine = h.get("probe_local_engine_metadata", telemetry_hw.probe_local_engine_metadata)
    git_sha_fn = h.get("git_head_sha", checkpoint_mod.git_head_sha)
    runner_sha_fn = h.get("runner_script_sha256", lambda: checkpoint_mod.runner_script_sha256(Path(__file__).resolve()))
    gpu_sampler = h.get("sample_gpu_telemetry", telemetry_hw.sample_gpu_telemetry)
    single_runner = h.get("run_single_c_delivery")

    cp_file = Path(checkpoint_path) if checkpoint_path else None
    checkpoint_mod.guard_checkpoint_path(cp_file, report_key, resume=resume, allow_shared_existing=_allow_shared_existing)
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
            avail, reason = check_sandbox(docker_image)
            if not avail:
                raise SandboxUnavailableError(
                    f"未检测到可用容器隔离环境（{reason}）；按默认安全策略停止自动执行模型生成代码。"
                    "请先配置容器沙箱，或使用 --exec-mode export-only 导出交付物供人工审查。"
                )
        need_judge = any(a in ("C011", "C111") for a in arms_pair)
        provider, judge_provider, pricing, is_remote = resolve_ep(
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
        "pricing": pricing_mod.build_pricing_fingerprint(pricing),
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

    current_engine_meta = probe_engine(provider) if (not dry_run and not is_remote) else {}
    if resumed_from_existing and not dry_run and not is_remote:
        checkpoint_mod.check_resume_engine_compat(prev_block.get("run_meta") if isinstance(prev_block, dict) else None, current_engine_meta, cp_file)

    if _validate_only:
        return {}

    run_meta, resume_runs, resume_record, base_timestamp = checkpoint_mod.resolve_resume_provenance(
        resumed_from_existing=resumed_from_existing,
        prev_block=prev_block,
        dry_run=dry_run,
        is_remote=is_remote,
        current_engine_meta=current_engine_meta,
        existing_count=len(deliveries),
        pending_keys=pending_c_keys,
        extra_meta={"single_output_cap": effective_single_cap},
        git_sha_fn=git_sha_fn,
        runner_sha_fn=runner_sha_fn,
        gpu_sampler=gpu_sampler,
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
                if single_runner is not None:
                    res = single_runner(
                        pid, arm,
                        worker_id=worker_id, judge_id=judge_id, dry_run=dry_run,
                        allow_remote=allow_remote, pricing_path=pricing_path,
                        max_usd=max_usd, max_single_tokens=max_single_tokens,
                        data_dir=data_dir, shared_cost=cost,
                        exec_mode=exec_mode, export_dir=export_dir, docker_image=docker_image,
                    )
                else:
                    res = run_single_c_delivery(
                        pid, arm,
                        worker_id=worker_id, judge_id=judge_id, dry_run=dry_run,
                        allow_remote=allow_remote, pricing_path=pricing_path,
                        max_usd=max_usd, max_single_tokens=max_single_tokens,
                        data_dir=data_dir, shared_cost=cost,
                        exec_mode=exec_mode, export_dir=export_dir, docker_image=docker_image,
                        _hooks=h,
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
                    checkpoint_mod.update_checkpoint_section(cp_file, report_key, _build_c_payload())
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
                    checkpoint_mod.update_checkpoint_section(cp_file, report_key, _build_c_payload())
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
                checkpoint_mod.update_checkpoint_section(cp_file, report_key, _build_c_payload())
        if stopped_by_budget or stopped_by_sandbox:
            break
    if cp_file and not cp_file.is_file():
        checkpoint_mod.update_checkpoint_section(cp_file, report_key, _build_c_payload())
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
    _hooks: dict[str, Any] | None = None,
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
        _hooks=_hooks,
    )


