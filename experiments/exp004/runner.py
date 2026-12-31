"""Synapse EXP-004 Gate-0 verifier and local/cloud pilot CLI entry point."""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

import argparse
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import experiments.common.checkpoint as checkpoint_mod
import experiments.common.cost_tracker as cost_tracker_mod
import experiments.common.endpoints as endpoints_mod
import experiments.common.pricing as pricing_mod
import experiments.common.sandbox as sandbox_mod
import experiments.common.telemetry_hw as telemetry_hw
import experiments.exp004.gate0 as _gate0
import experiments.exp004.pilot_c_ds as _pilot_c_ds
import experiments.exp004.pilots_krj as _pilots_krj
import synapse_core.context.prompt_builder as _prompt_builder
import synapse_core.providers.adapter as _adapter
import synapse_core.scheduling.judge as _judge
import synapse_core.scheduling.rules as _rules

# Canonical runtime namespace so monkeypatching ``runner.models.<fn>`` stays isolated from legacy facades.
class _ModelsNamespace:
    GUIDES = _prompt_builder.GUIDES
    chat = staticmethod(_adapter.chat)
    decision = staticmethod(_judge.decision)
    pop_decision_margin = staticmethod(_judge.pop_decision_margin)
    jev_accept = staticmethod(_judge.jev_accept)
    rule_kind = staticmethod(_rules.rule_kind)


models = _ModelsNamespace()

# Re-exported constants & exceptions
ROOT = _gate0.ROOT
EXP004_DIR = _gate0.EXP004_DIR
TASKS_CSV = _gate0.TASKS_CSV
BLOCKS_CSV = _gate0.BLOCKS_CSV
PROBLEMS_DIR = _gate0.PROBLEMS_DIR
PROTOCOL_VERSION = _gate0.PROTOCOL_VERSION
CHECKPOINT_SCHEMA_VERSION = _gate0.CHECKPOINT_SCHEMA_VERSION
VALID_C_ARMS = _gate0.VALID_C_ARMS
PILOT_R_PROBES = _gate0.PILOT_R_PROBES
K_FIXED_QUESTIONS = _gate0.K_FIXED_QUESTIONS

BudgetExceededError = cost_tracker_mod.BudgetExceededError
CostTracker = cost_tracker_mod.CostTracker
ResumeMismatchError = checkpoint_mod.ResumeMismatchError
SandboxUnavailableError = sandbox_mod.SandboxUnavailableError
SandboxExecutionError = sandbox_mod.SandboxExecutionError

# Re-exported helpers
utc_now = checkpoint_mod.utc_now
sha256_file = checkpoint_mod.sha256_file
sha256_text = checkpoint_mod.sha256_text
git_head_sha = checkpoint_mod.git_head_sha
load_pricing = pricing_mod.load_pricing
_load_saved_config = endpoints_mod.load_saved_config
resolve_experiment_endpoints = endpoints_mod.resolve_experiment_endpoints
estimate_messages_max_prompt_tokens = cost_tracker_mod.estimate_messages_max_prompt_tokens
_build_sanitized_subprocess_env = sandbox_mod.build_sanitized_subprocess_env
_guard_checkpoint_path = checkpoint_mod.guard_checkpoint_path
_update_checkpoint_section = checkpoint_mod.update_checkpoint_section
_atomic_write_json = checkpoint_mod.atomic_write_json
_build_pricing_fingerprint = pricing_mod.build_pricing_fingerprint
_engine_compat_fingerprint = checkpoint_mod.engine_compat_fingerprint
_check_resume_engine_compat = checkpoint_mod.check_resume_engine_compat

load_tasks_csv = _gate0.load_tasks_csv
load_blocks_csv = _gate0.load_blocks_csv
sanitize_starter_source = _gate0.sanitize_starter_source
validate_csv_tables = _gate0.validate_csv_tables
validate_problem_package = _gate0.validate_problem_package
run_pilot_r_offline = _gate0.run_pilot_r_offline
run_gate0 = _gate0.run_gate0

compose_k_messages = _pilots_krj.compose_k_messages
extract_strict_usage = _pilots_krj.extract_strict_usage
summarize_k_stage = _pilots_krj.summarize_k_stage
load_shared_material_for_problem = _pilots_krj.load_shared_material_for_problem
round1_family_schedule = _pilots_krj.round1_family_schedule

TaskBudget = _pilot_c_ds.TaskBudget
classify_delivery_failure = _pilot_c_ds.classify_delivery_failure
extract_multifile_blocks = _pilot_c_ds.extract_multifile_blocks
_apply_files_safely = _pilot_c_ds._apply_files_safely


def runner_script_sha256(script_path: Path | None = None) -> str:
    return checkpoint_mod.runner_script_sha256(script_path or Path(__file__).resolve())


def sample_gpu_telemetry() -> dict[str, Any] | None:
    return telemetry_hw.sample_gpu_telemetry(which_fn=shutil.which, run_fn=subprocess.run)


def _safe_sample_gpu_telemetry() -> dict[str, Any] | None:
    return telemetry_hw.safe_sample_gpu_telemetry(sample_gpu_telemetry)


def probe_local_engine_metadata(provider: dict[str, Any] | None) -> dict[str, Any]:
    return telemetry_hw.probe_local_engine_metadata(provider, urlopen_fn=urllib.request.urlopen)


def check_sandbox_available(docker_image: str = "python:3.12-slim") -> tuple[bool, str]:
    return sandbox_mod.check_sandbox_available(docker_image, which_fn=shutil.which, run_fn=subprocess.run)


def _run_unittest_in_dir(
    work_dir: Path,
    test_subdir: str,
    timeout: int = 30,
    *,
    exec_mode: str = "trusted_repo",
    docker_image: str = "python:3.12-slim",
) -> dict[str, Any]:
    return _gate0._run_unittest_in_dir(
        work_dir,
        test_subdir,
        timeout=timeout,
        exec_mode=exec_mode,
        docker_image=docker_image,
        check_sandbox_fn=check_sandbox_available,
        which_fn=shutil.which,
        run_fn=subprocess.run,
    )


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
    return cost_tracker_mod.chat_resilient_with_events(
        provider,
        messages,
        effort,
        max_tokens,
        timeout,
        temperature=temperature,
        is_remote=is_remote,
        cost_trackers=cost_trackers,
        chat_fn=models.chat,
        sleep_fn=time.sleep,
    )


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
    resp, _ = chat_resilient_with_events(
        provider,
        messages,
        effort,
        max_tokens,
        timeout,
        temperature=temperature,
        is_remote=is_remote,
        cost_trackers=cost_trackers,
    )
    return resp


def _current_hooks(*, include_single_delivery: bool = False) -> dict[str, Any]:
    hooks: dict[str, Any] = {
        "resolve_experiment_endpoints": resolve_experiment_endpoints,
        "probe_local_engine_metadata": probe_local_engine_metadata,
        "sample_gpu_telemetry": sample_gpu_telemetry,
        "git_head_sha": git_head_sha,
        "runner_script_sha256": runner_script_sha256,
        "check_sandbox_available": check_sandbox_available,
        "_run_unittest_in_dir": _run_unittest_in_dir,
        "chat_fn": models.chat,
        "decision_fn": models.decision,
        "pop_decision_margin_fn": models.pop_decision_margin,
        "jev_accept_fn": models.jev_accept,
        "rule_kind_fn": models.rule_kind,
        "sleep_fn": time.sleep,
    }
    if include_single_delivery:
        hooks["run_single_c_delivery"] = run_single_c_delivery
    return hooks


def run_pilot_r(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks())
    return _pilots_krj.run_pilot_r(*args, **kwargs)


def run_pilot_k(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks())
    return _pilots_krj.run_pilot_k(*args, **kwargs)


def run_pilot_j_classify(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks())
    return _pilots_krj.run_pilot_j_classify(*args, **kwargs)


def run_single_c_delivery(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks())
    return _pilot_c_ds.run_single_c_delivery(*args, **kwargs)


def run_pilot_c(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks(include_single_delivery=True))
    return _pilot_c_ds.run_pilot_c(*args, **kwargs)


def run_pilot_ds(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("_hooks", _current_hooks(include_single_delivery=True))
    return _pilot_c_ds.run_pilot_ds(*args, **kwargs)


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
            checkpoint_mod.update_checkpoint_section(out_path, sec_k, sec_v)
    print(text)

    ok = True
    for key in ("gate0", "pilot_r_offline", "pilot_r", "pilot_k", "pilot_c", "pilot_ds", "pilot_j_classify"):
        if key in report:
            ok = ok and bool(report[key].get("ok", False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

