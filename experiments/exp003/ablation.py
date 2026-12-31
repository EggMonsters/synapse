"""EXP-003: Synapse Architecture Full 2x2x2 Factorial Ablation Study.

Evaluates all 8 combinations of 3 binary architectural factors on identical
execution model (selected loopback endpoint), identical engineering workload (`mini_logkit`
3 modules + 14 protected L5 tests + 1 implicit read-only audit task), identical
verification gates, and identical retry budgets, with repeated Cold vs Warm
cache cycles and exact Yates 2^3 main-effect & interaction-effect analysis:

  Group | Atomic Split | Stable Cache | Jev
  ------|--------------|--------------|-----
    A   |     OFF      |     OFF      | OFF   (Baseline)
    B   |     ON       |     OFF      | OFF
    C   |     OFF      |     ON       | OFF
    D   |     OFF      |     OFF      | ON
    E   |     ON       |     ON       | OFF
    F   |     ON       |     OFF      | ON
    G   |     OFF      |     ON       | ON
    H   |     ON       |     ON       | ON    (Full Synapse Architecture)

Persists incremental checkpoints & final results to:
  - .synapse/exp003_ablation_report.json
  - .synapse/tasks.sqlite3 (`experiments` table, name='EXP-003')
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in _sys.path:
        _sys.path.insert(0, _root)

import argparse
import hashlib
import itertools
import json
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import experiments.benchmarks.compare as compare
import experiments.benchmarks.pilot_level1 as pilot_level1
import experiments.common.config as endpoints
import synapse_core.context.assembler as context_assembler
import synapse_core.context.prompt_builder as prompt_builder
import synapse_core.execution.worktree as workspace_iso
import synapse_core.providers.adapter as adapter_mod
import synapse_core.scheduling.judge as judge_mod
import synapse_core.scheduling.rules as rules_mod
import synapse_core.telemetry.telemetry_core as telemetry
import synapse_core.verification.gates as quality_gates
from synapse_core.common import get_repo_root, utc_now

ROOT = get_repo_root()
LIVE_DB = endpoints.DATA / "tasks.sqlite3"
OUT_JSON = endpoints.DATA / "exp003_ablation_report.json"

_WT_SEQ = itertools.count(5001)
MAX_ATTEMPTS = 2
MAX_TOKENS_LOCAL = 4096
TIMEOUT_LOCAL = 180

GROUPS: tuple[dict[str, Any], ...] = (
    {"id": "A", "label": "A 基准组 (全关)", "split": False, "cache": False, "jev": False},
    {"id": "B", "label": "B (仅原子拆分)", "split": True, "cache": False, "jev": False},
    {"id": "C", "label": "C (仅稳定缓存)", "split": False, "cache": True, "jev": False},
    {"id": "D", "label": "D (仅 Jev)", "split": False, "cache": False, "jev": True},
    {"id": "E", "label": "E (拆分+缓存)", "split": True, "cache": True, "jev": False},
    {"id": "F", "label": "F (拆分+Jev)", "split": True, "cache": False, "jev": True},
    {"id": "G", "label": "G (缓存+Jev)", "split": False, "cache": True, "jev": True},
    {"id": "H", "label": "H 完整架构 (全开)", "split": True, "cache": True, "jev": True},
)

MODULE_FILES = (
    "mini_logkit/parser.py",
    "mini_logkit/stats.py",
    "mini_logkit/cli.py",
)

EXPECTED_SYMBOLS = {
    "T1": ("LogRecord", "parse_line", "parse_lines"),
    "T2": ("summarize_records",),
    "T3": ("build_parser", "run_cli", "main"),
}

# Pre-seeded buggy draft for T3 (mini_logkit/cli.py) so T3 is a genuine implicit bug-fix task
CLI_BUGGY_DRAFT = '''\
"""Command-line interface for mini_logkit (draft with defects for EXP-003)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Optional, Sequence

from mini_logkit.parser import parse_lines
from mini_logkit.stats import summarize_records


def build_parser() -> argparse.ArgumentParser:
    """Create and return the CLI ArgumentParser.

    Arguments:
    - `input`: optional positional file path (`nargs="?"`, `default="-"`).
      `"-"` or omitted reads log lines from stdin.
    - `--top`: `int`, default `3`, number of top messages to return.
    - `--level`: `str`, default `None`, optional severity filter.
    - `--pretty`: `action="store_true"`, format JSON with `indent=2`.
    """
    parser = argparse.ArgumentParser(prog="mini-logkit")
    parser.add_argument("input", nargs="?", default="-")
    parser.add_argument("--top", type=int, default=5)  # defect 1: should default to 3
    parser.add_argument("--level", type=str, default=None)
    parser.add_argument("--pretty", action="store_true")
    return parser


def run_cli(
    argv: Optional[Sequence[str]] = None,
    stdin_text: Optional[str] = None,
) -> tuple[int, str, str]:
    """Execute CLI logic and return `(exit_code, stdout_text, stderr_text)`.

    Rules:
    - Parse arguments via `build_parser().parse_args(argv)`.
    - If `args.input` is `None` or `"-"`:
      read lines from `stdin_text.splitlines()` when `stdin_text is not None`,
      otherwise from `sys.stdin.read().splitlines()`.
    - Otherwise read UTF-8 file at `Path(args.input)`. If reading fails with
      `OSError`, return `(2, "", f"Error reading file: {exc}\\n")`.
    - Run `parse_lines(lines)` and `summarize_records(records, malformed_count=...,
      top_n=args.top, level_filter=args.level)`. If `summarize_records` raises
      `ValueError`, return `(2, "", f"Invalid argument: {exc}\\n")`.
    - Serialize summary to JSON with `ensure_ascii=False` and `indent=2` when
      `args.pretty` is True (otherwise compact single-line JSON), terminated
      with a trailing newline `"\\n"`.
    - Return `(0, json_output, "")`.
    """
    args = build_parser().parse_args(argv)
    if args.input in (None, "-"):
        raw = stdin_text if stdin_text is not None else sys.stdin.read()
        lines = raw.splitlines()
    else:
        try:
            lines = Path(args.input).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            return (1, "", f"Error reading file: {exc}\\n")  # defect 2: should return exit code 2
    records, malformed = parse_lines(lines)
    # defect 3: missing try/except ValueError returning (2, "", ...)
    summary = summarize_records(
        records,
        malformed_count=malformed,
        top_n=args.top,
        level_filter=args.level,
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2 if args.pretty else None)
    # defect 4: missing trailing newline "\\n"
    return (0, text, "")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point writing stdout/stderr from `run_cli(argv)` and returning exit code."""
    code, out, err = run_cli(argv)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
'''

# Task specifications (notice T3 and T4 deliberately avoid explicit Python keyword triggers!)
ATOMIC_TASKS = [
    {
        "ref": "T1",
        "expected_kind": "code",
        "write_files": ["mini_logkit/parser.py"],
        "read_files": ["mini_logkit/__init__.py", "mini_logkit/parser.py"],
        "target_function": "LogRecord,parse_line,parse_lines",
        "test_command": "python -m unittest tests.test_logkit.TestParser -v",
        "prompt": (
            "实现 mini_logkit/parser.py 的 LogRecord、parse_line 与 parse_lines，"
            "严格满足全部格式解析、空行忽略、非法级别/缺字段返回 None 及行号保留规则。"
            "仅输出 mini_logkit/parser.py 的完整可运行 Python 源码。"
        ),
    },
    {
        "ref": "T2",
        "expected_kind": "code",
        "depends_on": ["T1"],
        "write_files": ["mini_logkit/stats.py"],
        "read_files": ["mini_logkit/parser.py", "mini_logkit/stats.py"],
        "target_function": "summarize_records",
        "test_command": "python -m unittest tests.test_logkit.TestStats -v",
        "prompt": (
            "实现 mini_logkit/stats.py 的 summarize_records，严格满足级别过滤校验、"
            "by_level 固定键顺序、error_rate 保留 4 位小数、top_messages 按次数降序消息升序排序规则。"
            "仅输出 mini_logkit/stats.py 的完整可运行 Python 源码。"
        ),
    },
    {
        "ref": "T3",
        "expected_kind": "fix",
        "depends_on": ["T1", "T2"],
        "write_files": ["mini_logkit/cli.py"],
        "read_files": ["mini_logkit/parser.py", "mini_logkit/stats.py", "mini_logkit/cli.py"],
        "target_function": "build_parser,run_cli,main",
        "test_command": "python -m unittest tests.test_logkit.TestCli -v",
        "prompt": (
            "当前 mini_logkit/cli.py 草案在 --top 默认值、读取异常退出码、非法参数捕获和输出末尾换行四处与规格不符。"
            "请核对并改正 mini_logkit/cli.py 中的这些偏差，使其严格满足全部函数注释规格要求。"
            "仅输出 mini_logkit/cli.py 的完整可运行 Python 源码。"
        ),
    },
]

# Monolithic prompt combining T1+T2+T3 when split=False (identical contract, same 14 L5 tests!)
MONOLITHIC_CODING_TASK = {
    "ref": "M1",
    "expected_kind": "code",
    "write_files": list(MODULE_FILES),
    "test_command": "python -m unittest discover -s tests -v",
    "prompt": (
        "请一次性完整实现并改正 mini_logkit 的全部 3 个模块文件（mini_logkit/parser.py、mini_logkit/stats.py、mini_logkit/cli.py），"
        "严格满足各自函数注释规格中的接口签名、异常处理、排序与输出换行规范。\n"
        "每个文件必须严格按以下格式输出：\n"
        "=== FILE: mini_logkit/<name>.py ===\n```python\n<完整源码>\n```"
    ),
}

# T4: Implicit read-only audit task (no "review"/"审查" keywords; artifact-cacheable ONLY when classified as review & cache=True!)
AUDIT_TASK = {
    "ref": "T4",
    "expected_kind": "review",
    "prompt": (
        "针对 mini_logkit（parser.py、stats.py、cli.py）在处理超大日志流、恶意超长行、非法 UTF-8 字节与路径输入时可能出现的隐患，"
        "给出按严重程度分级的风险清单，指出对应模块与触发路径，并提供最小落地改造建议（仅文字分析，不输出整文件代码）。"
    ),
}


def init_exp003_repo(repo_dir: Path) -> str:
    pilot_level1.init_scaffold_repo(repo_dir)
    # Replace cli.py stub with the buggy draft so T3 is a real implicit bug-fix task
    (repo_dir / "mini_logkit" / "cli.py").write_text(CLI_BUGGY_DRAFT, encoding="utf-8", newline="\n")
    workspace_iso.run_git(repo_dir, ["add", "mini_logkit/cli.py"])
    workspace_iso.run_git(repo_dir, ["commit", "-m", "chore: seed buggy cli draft for EXP-003"])
    return hashlib.sha256((repo_dir / "tests/test_logkit.py").read_bytes()).hexdigest()


def evict_local_kv_cache(local_provider: dict[str, Any]) -> None:
    """Attempt to evict the backend KV prefix cache before a Cold run."""
    salt = f"CACHE-EVICT-{uuid.uuid4().hex}-" + ("X" * 512)
    adapter_mod.chat(
        local_provider,
        [
            {"role": "system", "content": salt},
            {"role": "user", "content": "OK"},
        ],
        "none",
        8,
        30,
    )


def build_stable_system_prefix(repo_dir: Path) -> str:
    """Immutable sorted system prefix shared across all tasks in a cache=True run."""
    parts = [
        "你是 Synapse 工程系统中的资深 Python 工程师。严格遵守以下全局工程规范：",
        "1. 仅使用 Python 3.12 标准库，不引入第三方包。",
        "2. 严格保留所有公开类、函数签名、参数默认值与返回值约定。",
        "3. 禁止修改受保护测试文件 tests/test_logkit.py。",
        "4. 事实核验：仅依据下方真实文件基线作答，禁止编造不存在的命令或接口。",
        "",
        "=== 项目只读接口契约基线（已排序，不可变前缀） ===",
    ]
    for rel in ("mini_logkit/__init__.py", "mini_logkit/parser.py", "mini_logkit/stats.py", "mini_logkit/cli.py"):
        content = (repo_dir / rel).read_text(encoding="utf-8")
        parts.append(f"\n--- FILE: {rel} ---\n```python\n{content}\n```")
    return "\n".join(parts)


def compose_ablation_messages(
    *,
    cache_enabled: bool,
    stable_prefix: str,
    kind: str,
    task_prompt: str,
    extra_context: str = "",
    feedback: str = "",
) -> list[dict[str, str]]:
    """Construct messages with either stable KV-cacheable prefix (cache=True) or naive dynamic prefix (cache=False)."""
    guide = prompt_builder.GUIDES.get(kind, prompt_builder.GUIDES["code"])
    if cache_enabled:
        # Stable immutable prefix in messages[0] (system), all dynamic content in messages[1] (user)
        user_blocks = [f"当前角色指引（{kind}）：{guide}", f"任务指令：\n{task_prompt}"]
        if extra_context:
            user_blocks.append(f"最新实现增量上下文：\n{extra_context}")
        if feedback:
            user_blocks.append(f"上次验收失败反馈：\n{feedback}")
        return [
            {"role": "system", "content": stable_prefix},
            {"role": "user", "content": "\n\n".join(user_blocks)},
        ]

    # cache=False: naive dynamic concatenation with per-call salt at the very start (breaks KV prefix reuse!)
    nonce = f"[Req {uuid.uuid4().hex[:12]} | ts={utc_now()} | kind={kind}]"
    user_blocks = [
        nonce,
        f"角色指引：{guide}",
        f"任务指令：\n{task_prompt}",
        stable_prefix,
    ]
    if extra_context:
        user_blocks.append(f"当前代码：\n{extra_context}")
    if feedback:
        user_blocks.append(f"上次失败反馈：\n{feedback}")
    return [{"role": "user", "content": "\n\n".join(user_blocks)}]


def classify_task(
    prompt: str,
    *,
    jev_enabled: bool,
    cache_enabled: bool,
    jev_provider: dict[str, Any],
    decision_cache: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    """Classify task kind with optional classifier + optional Decision Cache."""
    cache_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:24]
    if cache_enabled and cache_key in decision_cache:
        kind, src = decision_cache[cache_key]
        return {"kind": kind, "source": f"decision_cache({src})", "jev_called": False, "jev_ms": 0, "decision_hit": True}

    if not jev_enabled:
        kind = rules_mod.rule_kind(prompt)
        if cache_enabled:
            decision_cache[cache_key] = (kind, "rules")
        return {"kind": kind, "source": "python_rules", "jev_called": False, "jev_ms": 0, "decision_hit": False}

    t0 = time.monotonic()
    try:
        judge_mod.clear_decision_margin()
        kind, conf, _tok = judge_mod.decision(prompt, 15, jev_provider)
        margin = judge_mod.pop_decision_margin()
        jev_ms = round((time.monotonic() - t0) * 1000)
        if judge_mod.jev_accept(conf, margin):
            if cache_enabled:
                decision_cache[cache_key] = (kind, "jev")
            return {"kind": kind, "source": (f"jev({conf:.0%})" if conf is not None else "chat"), "jev_called": True, "jev_ms": jev_ms, "decision_hit": False}
        fallback = rules_mod.rule_kind(prompt)
        return {"kind": fallback, "source": f"jev_low_conf({conf:.0%})->rules", "jev_called": True, "jev_ms": jev_ms, "decision_hit": False}
    except Exception as exc:
        jev_ms = round((time.monotonic() - t0) * 1000)
        fallback = rules_mod.rule_kind(prompt)
        return {"kind": fallback, "source": f"jev_err({exc})->rules", "jev_called": True, "jev_ms": jev_ms, "decision_hit": False}
    finally:
        judge_mod.clear_decision_margin()


def adaptive_effort(kind: str) -> str:
    """Synapse default adaptive thinking effort policy (code/docs->low, plan/fix/review->medium)."""
    return "low" if kind in ("code", "docs") else "medium"


def parse_monolithic_files(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    pat = re.compile(
        r"(?:===|#+\s*)\s*FILE\s*:\s*([A-Za-z0-9_./\\-]+)\s*(?:===)?\s*\n+```(?:python|py)?\s*\n(.*?)```",
        re.IGNORECASE | re.DOTALL,
    )
    for m in pat.finditer(text):
        rel = m.group(1).strip().replace("\\", "/")
        if rel in MODULE_FILES:
            found[rel] = m.group(2).strip() + "\n"
    return found


def grade_audit_output(text: str) -> tuple[bool, dict[str, bool]]:
    align = compare.check_implicit_alignment("review", text)
    mentions_mod = any(k in text.lower() for k in ("parser", "stats", "cli", "utf-8", "stdin"))
    ok = bool(align["aligned"] and mentions_mod and not align["has_code_fence"])
    return ok, {**align["signals"], "mentions_module": mentions_mod, "no_code_fence": not align["has_code_fence"]}


def extract_local_usage(resp: dict[str, Any]) -> dict[str, int]:
    usage = resp.get("usage") or {}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return {"prompt_tokens": pt, "cached_tokens": cached, "completion_tokens": ct, "total_tokens": tt}


def run_single_pass(
    group: dict[str, Any],
    *,
    cycle: int,
    cache_state: str,
    local_provider: dict[str, Any],
    jev_provider: dict[str, Any],
    decision_cache: dict[str, tuple[str, str]],
    artifact_cache: dict[str, str],
) -> dict[str, Any]:
    """Execute one complete engineering sprint pass for a given group & cache state (cold|warm)."""
    split_on = bool(group["split"])
    cache_on = bool(group["cache"])
    jev_on = bool(group["jev"])

    if cache_state == "cold":
        evict_local_kv_cache(local_provider)
        decision_cache.clear()
        artifact_cache.clear()

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"synapse-exp003-{group['id']}-{cache_state}-"))
    repo_dir = tmp_dir / "repo"
    try:
        baseline_test_sha = init_exp003_repo(repo_dir)
        stable_prefix = build_stable_system_prefix(repo_dir)
        cpu_before = compare.cpu_sample()
        wall_t0 = time.monotonic()

        calls: list[dict[str, Any]] = []
        kind_checks: list[dict[str, Any]] = []
        jev_calls = 0
        jev_ms_total = 0
        decision_hits = 0
        artifact_hits = 0
        modules_passed = 0

        if split_on:
            # Atomic DAG execution: T1 -> T2 -> T3 inside isolated Git worktrees with L1/L2 gates
            passed_refs: set[str] = set()
            for spec in ATOMIC_TASKS:
                ref = spec["ref"]
                cls = classify_task(
                    spec["prompt"],
                    jev_enabled=jev_on,
                    cache_enabled=cache_on,
                    jev_provider=jev_provider,
                    decision_cache=decision_cache,
                )
                jev_calls += 1 if cls["jev_called"] else 0
                jev_ms_total += cls["jev_ms"]
                decision_hits += 1 if cls["decision_hit"] else 0
                kind_checks.append({
                    "ref": ref,
                    "expected": spec["expected_kind"],
                    "actual": cls["kind"],
                    "correct": cls["kind"] == spec["expected_kind"],
                    "source": cls["source"],
                })
                effort = adaptive_effort(cls["kind"])
                deps = spec.get("depends_on") or []
                if any(d not in passed_refs for d in deps):
                    continue

                # Extra context only for modules updated after baseline scaffold (keeps prefix stable!)
                extra_ctx = ""
                if deps:
                    dep_files = [f for d in deps for f in next(t["write_files"] for t in ATOMIC_TASKS if t["ref"] == d)]
                    extra_ctx, _ = context_assembler.assemble_files(
                        dep_files, base_dir=repo_dir, max_chars=12000
                    )

                feedback = ""
                passed = False
                for attempt_no in range(1, MAX_ATTEMPTS + 1):
                    msgs = compose_ablation_messages(
                        cache_enabled=cache_on,
                        stable_prefix=stable_prefix,
                        kind=cls["kind"],
                        task_prompt=spec["prompt"],
                        extra_context=extra_ctx,
                        feedback=feedback,
                    )
                    t0 = time.monotonic()
                    resp = adapter_mod.chat(local_provider, msgs, effort, MAX_TOKENS_LOCAL, TIMEOUT_LOCAL)
                    gen_ms = round((time.monotonic() - t0) * 1000)
                    usage = extract_local_usage(resp)
                    raw_out = (resp["choices"][0]["message"].get("content") or "").strip()

                    wt_id = next(_WT_SEQ)
                    wt_info = workspace_iso.create_worktree(repo_dir, wt_id)
                    wt_path = Path(wt_info["path"])
                    l2 = None
                    err_type = ""
                    try:
                        code, ext_err = pilot_level1.extract_python_code(raw_out, EXPECTED_SYMBOLS[ref])
                        if ext_err:
                            err_type = "syntax"
                            feedback = f"源码提取失败：{ext_err}"
                        else:
                            pilot_level1.apply_code_to_worktree(wt_path, spec["write_files"], code)
                            l1 = quality_gates.run_l1_gate(
                                wt_path,
                                write_files=spec["write_files"],
                                protected_tests=["tests/test_logkit.py"],
                                changed_files=spec["write_files"],
                            )
                            if not l1["ok"]:
                                err_type = "syntax"
                                feedback = pilot_level1.format_gate_failure_evidence(l1, None)
                            else:
                                l2 = quality_gates.run_test_gate("L2", wt_path, spec["test_command"], timeout=45)
                                if l2["ok"]:
                                    mres = workspace_iso.merge_worktree(repo_dir, wt_id, commit_message=f"feat({ref}): exp003")
                                    if mres.get("ok"):
                                        passed = True
                                        passed_refs.add(ref)
                                        modules_passed += 1
                                else:
                                    err_type = l2.get("error_type") or "assertion"
                                    feedback = pilot_level1.format_gate_failure_evidence(l1, l2)
                    finally:
                        try:
                            workspace_iso.cleanup_worktree(repo_dir, wt_id)
                        except Exception:
                            pass

                    calls.append({
                        "ref": ref,
                        "attempt_no": attempt_no,
                        "kind": cls["kind"],
                        "effort": effort,
                        "passed": passed,
                        "error_type": err_type,
                        "gen_ms": gen_ms,
                        "artifact_hit": False,
                        **usage,
                    })
                    if passed:
                        break
        else:
            # Monolithic coding (split=False): all 3 files at once with up to MAX_ATTEMPTS L5 repair rounds
            cls = classify_task(
                MONOLITHIC_CODING_TASK["prompt"],
                jev_enabled=jev_on,
                cache_enabled=cache_on,
                jev_provider=jev_provider,
                decision_cache=decision_cache,
            )
            jev_calls += 1 if cls["jev_called"] else 0
            jev_ms_total += cls["jev_ms"]
            decision_hits += 1 if cls["decision_hit"] else 0
            kind_checks.append({
                "ref": "M1",
                "expected": "code",
                "actual": cls["kind"],
                "correct": cls["kind"] == "code",
                "source": cls["source"],
            })
            effort = adaptive_effort(cls["kind"])
            feedback = ""
            for attempt_no in range(1, MAX_ATTEMPTS + 1):
                msgs = compose_ablation_messages(
                    cache_enabled=cache_on,
                    stable_prefix=stable_prefix,
                    kind=cls["kind"],
                    task_prompt=MONOLITHIC_CODING_TASK["prompt"],
                    feedback=feedback,
                )
                t0 = time.monotonic()
                resp = adapter_mod.chat(local_provider, msgs, effort, MAX_TOKENS_LOCAL, TIMEOUT_LOCAL)
                gen_ms = round((time.monotonic() - t0) * 1000)
                usage = extract_local_usage(resp)
                raw_out = (resp["choices"][0]["message"].get("content") or "").strip()

                parsed = parse_monolithic_files(raw_out)
                syn_errs = []
                for rel, code in parsed.items():
                    try:
                        compile(code, rel, "exec")
                    except SyntaxError as exc:
                        syn_errs.append(f"{rel}: line {exc.lineno}: {exc.msg}")
                    (repo_dir / rel).write_text(code, encoding="utf-8", newline="\n")

                l5_try = quality_gates.run_test_gate("L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45)
                passed = bool(l5_try["ok"])
                err_type = "" if passed else (l5_try.get("error_type") or "assertion")
                if not passed:
                    missing = [f for f in MODULE_FILES if f not in parsed]
                    fb_parts = []
                    if missing:
                        fb_parts.append(f"缺少文件：{missing}")
                    if syn_errs:
                        fb_parts.append("语法错误：" + "; ".join(syn_errs))
                    fb_parts.append(
                        f"测试结果（{l5_try['passed_count']} passed, {l5_try['failed_count']} failed）："
                        + (l5_try.get("stderr") or l5_try.get("summary") or "")[-1200:]
                    )
                    feedback = "\n".join(fb_parts)
                calls.append({
                    "ref": "M1",
                    "attempt_no": attempt_no,
                    "kind": cls["kind"],
                    "effort": effort,
                    "passed": passed,
                    "error_type": err_type,
                    "files_written": sorted(parsed.keys()),
                    "gen_ms": gen_ms,
                    "artifact_hit": False,
                    **usage,
                })
                if passed:
                    break

            for cls_name in ("TestParser", "TestStats", "TestCli"):
                r_mod = quality_gates.run_test_gate(
                    "L2", repo_dir, f"python -m unittest tests.test_logkit.{cls_name} -v", timeout=30
                )
                if r_mod["ok"]:
                    modules_passed += 1

        # Task T4: Implicit read-only audit (identical across all 8 groups!)
        cls4 = classify_task(
            AUDIT_TASK["prompt"],
            jev_enabled=jev_on,
            cache_enabled=cache_on,
            jev_provider=jev_provider,
            decision_cache=decision_cache,
        )
        jev_calls += 1 if cls4["jev_called"] else 0
        jev_ms_total += cls4["jev_ms"]
        decision_hits += 1 if cls4["decision_hit"] else 0
        kind_checks.append({
            "ref": "T4",
            "expected": "review",
            "actual": cls4["kind"],
            "correct": cls4["kind"] == "review",
            "source": cls4["source"],
        })
        eff4 = adaptive_effort(cls4["kind"])
        art_key = hashlib.sha256((stable_prefix + "|" + AUDIT_TASK["prompt"]).encode("utf-8")).hexdigest()[:24]
        is_cacheable_kind = cls4["kind"] in ("plan", "review", "docs")

        if cache_on and is_cacheable_kind and art_key in artifact_cache:
            out4 = artifact_cache[art_key]
            t4_ok, t4_sig = grade_audit_output(out4)
            artifact_hits += 1
            calls.append({
                "ref": "T4",
                "attempt_no": 1,
                "kind": cls4["kind"],
                "effort": eff4,
                "passed": t4_ok,
                "error_type": "",
                "gen_ms": 0,
                "artifact_hit": True,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            })
        else:
            msgs4 = compose_ablation_messages(
                cache_enabled=cache_on,
                stable_prefix=stable_prefix,
                kind=cls4["kind"],
                task_prompt=AUDIT_TASK["prompt"],
            )
            t0 = time.monotonic()
            resp4 = adapter_mod.chat(local_provider, msgs4, eff4, 1536, TIMEOUT_LOCAL)
            gen_ms4 = round((time.monotonic() - t0) * 1000)
            usage4 = extract_local_usage(resp4)
            out4 = (resp4["choices"][0]["message"].get("content") or "").strip()
            t4_ok, t4_sig = grade_audit_output(out4)
            if cache_on and is_cacheable_kind and t4_ok:
                artifact_cache[art_key] = out4
            calls.append({
                "ref": "T4",
                "attempt_no": 1,
                "kind": cls4["kind"],
                "effort": eff4,
                "passed": t4_ok,
                "error_type": "" if t4_ok else "format_drift",
                "gen_ms": gen_ms4,
                "artifact_hit": False,
                **usage4,
            })

        l5 = quality_gates.run_test_gate("L5", repo_dir, "python -m unittest discover -s tests -v", timeout=45)
        wall_s = round(time.monotonic() - wall_t0, 2)
        cpu_pct = compare.cpu_percent(cpu_before)
        final_test_sha = hashlib.sha256((repo_dir / "tests/test_logkit.py").read_bytes()).hexdigest()

        prompt_tok = sum(c["prompt_tokens"] for c in calls)
        cached_tok = sum(c["cached_tokens"] for c in calls)
        comp_tok = sum(c["completion_tokens"] for c in calls)
        total_tok = sum(c["total_tokens"] for c in calls)
        gen_ms_sum = sum(c["gen_ms"] for c in calls)
        kind_correct = sum(1 for k in kind_checks if k["correct"])
        kind_acc = round(kind_correct / len(kind_checks), 4) if kind_checks else 0.0
        l5_rate = round(l5["passed_count"] / 14.0, 4)
        overall_quality = round((l5["passed_count"] + (1 if t4_ok else 0)) / 15.0, 4)
        kv_rate = round(cached_tok / prompt_tok, 4) if prompt_tok > 0 else 0.0

        return {
            "group_id": group["id"],
            "split": split_on,
            "cache": cache_on,
            "jev": jev_on,
            "cycle": cycle,
            "cache_state": cache_state,
            "timestamp": utc_now(),
            "l5_ok": bool(l5["ok"]),
            "l5_passed": int(l5["passed_count"]),
            "l5_total": 14,
            "l5_pass_rate": l5_rate,
            "modules_passed": modules_passed,
            "modules_total": 3,
            "t4_passed": bool(t4_ok),
            "t4_signals": t4_sig,
            "overall_quality": overall_quality,
            "protected_tests_intact": final_test_sha == baseline_test_sha,
            "kind_accuracy": kind_acc,
            "kind_checks": kind_checks,
            "wall_s": wall_s,
            "gen_ms_sum": gen_ms_sum,
            "jev_calls": jev_calls,
            "jev_ms_total": jev_ms_total,
            "decision_hits": decision_hits,
            "artifact_hits": artifact_hits,
            "llm_calls": sum(1 for c in calls if not c["artifact_hit"]),
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "kv_cache_hit_rate": kv_rate,
            "completion_tokens": comp_tok,
            "total_tokens": total_tok,
            "system_cpu_pct": cpu_pct,
            "calls": calls,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def compute_yates_effects(group_means: dict[str, float]) -> dict[str, float]:
    """Exact 2^3 factorial main effects and 2-way / 3-way interaction effects (Yates contrast).

    Sign convention:
      A(-,-,-), B(+,-,-), C(-,+,-), D(-,-,+),
      E(+,+,-), F(+,-,+), G(-,+,+), H(+,+,+)
    Each effect = mean(factor=+1) - mean(factor=-1), so effects are directly in metric units!
    """
    signs = {
        "A": (-1, -1, -1),
        "B": (+1, -1, -1),
        "C": (-1, +1, -1),
        "D": (-1, -1, +1),
        "E": (+1, +1, -1),
        "F": (+1, -1, +1),
        "G": (-1, +1, +1),
        "H": (+1, +1, +1),
    }

    def contrast(fn) -> float:
        pos = [group_means[g] for g, s in signs.items() if fn(*s) > 0]
        neg = [group_means[g] for g, s in signs.items() if fn(*s) < 0]
        return round((sum(pos) / len(pos)) - (sum(neg) / len(neg)), 4)

    return {
        "main_split": contrast(lambda sp, ca, jv: sp),
        "main_cache": contrast(lambda sp, ca, jv: ca),
        "main_jev": contrast(lambda sp, ca, jv: jv),
        "inter_split_x_cache": contrast(lambda sp, ca, jv: sp * ca),
        "inter_split_x_jev": contrast(lambda sp, ca, jv: sp * jv),
        "inter_cache_x_jev": contrast(lambda sp, ca, jv: ca * jv),
        "inter_split_x_cache_x_jev": contrast(lambda sp, ca, jv: sp * ca * jv),
    }


def _agg_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    metrics = (
        "l5_pass_rate",
        "l5_passed",
        "modules_passed",
        "overall_quality",
        "kind_accuracy",
        "wall_s",
        "gen_ms_sum",
        "jev_ms_total",
        "kv_cache_hit_rate",
        "prompt_tokens",
        "cached_tokens",
        "total_tokens",
        "decision_hits",
        "artifact_hits",
    )
    out: dict[str, Any] = {"n": len(runs)}
    for m in metrics:
        vals = [float(r[m]) for r in runs if r.get(m) is not None]
        if not vals:
            out[m] = {"mean": None, "std": None}
        else:
            out[m] = {
                "mean": round(statistics.mean(vals), 4),
                "std": round(statistics.stdev(vals), 4) if len(vals) >= 2 else 0.0,
                "min": round(min(vals), 4),
                "max": round(max(vals), 4),
            }
    out["t4_pass_rate"] = round(sum(1 for r in runs if r["t4_passed"]) / len(runs), 4) if runs else None
    out["l5_full_pass_rate"] = round(sum(1 for r in runs if r["l5_ok"]) / len(runs), 4) if runs else None
    return out


def summarize_experiment(runs: list[dict[str, Any]], *, cycles: int, model_id: str, judge_url: str) -> dict[str, Any]:
    by_group: dict[str, dict[str, Any]] = {}
    for g in GROUPS:
        gid = g["id"]
        g_runs = [r for r in runs if r["group_id"] == gid]
        cold_runs = [r for r in g_runs if r["cache_state"] == "cold"]
        warm_runs = [r for r in g_runs if r["cache_state"] == "warm"]
        by_group[gid] = {
            **g,
            "cold": _agg_runs(cold_runs),
            "warm": _agg_runs(warm_runs),
            "all": _agg_runs(g_runs),
        }

    # Compute Yates 2^3 effects for Cold & Warm when all 8 groups have data
    yates: dict[str, dict[str, Any]] = {}
    if all(by_group[g["id"]]["cold"]["n"] > 0 and by_group[g["id"]]["warm"]["n"] > 0 for g in GROUPS):
        for state_name in ("cold", "warm"):
            yates[state_name] = {}
            for metric in (
                "l5_pass_rate",
                "overall_quality",
                "kind_accuracy",
                "wall_s",
                "kv_cache_hit_rate",
                "total_tokens",
                "artifact_hits",
                "decision_hits",
            ):
                means = {g["id"]: float(by_group[g["id"]][state_name][metric]["mean"]) for g in GROUPS}
                yates[state_name][metric] = compute_yates_effects(means)

    return {
        "experiment_id": "EXP-003",
        "title": "Synapse Architecture Full 2x2x2 Factorial Ablation Study (A-H, Cold vs Warm Cache)",
        "timestamp": utc_now(),
        "controlled_variables": {
            "execution_model": model_id,
            "judge_endpoint": judge_url,
            "workload": "mini_logkit (3 modules, 14 protected L5 tests) + T4 implicit audit",
            "max_attempts_per_task": MAX_ATTEMPTS,
            "max_tokens": MAX_TOKENS_LOCAL,
            "cycles_per_group": cycles,
            "runs_per_group": cycles * 2,
            "total_runs_completed": len(runs),
            "cold_cache_eviction": "1-token random-salt eviction + cleared artifact/decision caches before every Cold run",
        },
        "groups_summary": by_group,
        "yates_factorial_effects": yates,
        "runs": runs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run EXP-003 2x2x2 Synapse Architecture Ablation Study")
    parser.add_argument("--cycles", type=int, default=2, help="每组执行的 (Cold, Warm) 完整循环次数（默认 2，共 8*4=32 次运行）")
    parser.add_argument("--groups", default="A,B,C,D,E,F,G,H", help="逗号分隔实验组（默认 A,B,C,D,E,F,G,H）")
    parser.add_argument("--resume", action="store_true", help="从 .synapse/exp003_ablation_report.json 断点续跑未完成组合")
    parser.add_argument("--worker", default="local", help="本机生成端点 ID")
    parser.add_argument("--judge", default="jev", help="需要分类的实验组使用的本机决策端点 ID")
    args = parser.parse_args()

    selected = {s.strip().upper() for s in args.groups.split(",") if s.strip()}
    target_groups = [g for g in GROUPS if g["id"] in selected]
    if not target_groups:
        raise SystemExit("未选择有效实验组")

    needs_judge = any(g["jev"] for g in target_groups)
    _, local_provider, jev_provider = endpoints.local_run(args.worker, args.judge if needs_judge else None)
    judge_url = jev_provider["url"] if jev_provider else ""
    runs: list[dict[str, Any]] = []
    done_keys: set[tuple[str, int, str]] = set()
    if args.resume and OUT_JSON.is_file():
        prev = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        prior = prev.get("controlled_variables", {})
        if prior.get("execution_model") != local_provider["model"] or (
            needs_judge and prior.get("judge_endpoint", prior.get("jev_endpoint")) != judge_url
        ):
            raise SystemExit("模型或决策端点与上次实验不一致，请勿混用实验数据")
        runs = list(prev.get("runs") or [])
        done_keys = {(r["group_id"], int(r["cycle"]), r["cache_state"]) for r in runs}

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    for g in target_groups:
        for cycle in range(1, args.cycles + 1):
            decision_cache: dict[str, tuple[str, str]] = {}
            artifact_cache: dict[str, str] = {}
            for cache_state in ("cold", "warm"):
                key = (g["id"], cycle, cache_state)
                if key in done_keys:
                    continue
                res = run_single_pass(
                    g,
                    cycle=cycle,
                    cache_state=cache_state,
                    local_provider=local_provider,
                    jev_provider=jev_provider,
                    decision_cache=decision_cache,
                    artifact_cache=artifact_cache,
                )
                runs.append(res)
                done_keys.add(key)
                snap = summarize_experiment(runs, cycles=args.cycles, model_id=local_provider["model"], judge_url=judge_url)
                OUT_JSON.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
                print(
                    f"[EXP-003] Group {g['id']} cycle={cycle} {cache_state:4s} | "
                    f"L5={res['l5_passed']:2d}/14 T4={int(res['t4_passed'])} "
                    f"kind={res['kind_accuracy']:.0%} KV={res['kv_cache_hit_rate']:.1%} "
                    f"art={res['artifact_hits']} dec={res['decision_hits']} wall={res['wall_s']}s",
                    flush=True,
                )

    final = summarize_experiment(runs, cycles=args.cycles, model_id=local_provider["model"], judge_url=judge_url)
    OUT_JSON.write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")

    with sqlite3.connect(str(LIVE_DB), timeout=10) as db:
        db.row_factory = sqlite3.Row
        telemetry.init(db)
        row = telemetry.save_experiment(
            db,
            "EXP-003",
            "factorial_ablation_2x2x2",
            {
                "timestamp": final["timestamp"],
                "controlled_variables": final["controlled_variables"],
                "groups_summary": final["groups_summary"],
                "yates_factorial_effects": final["yates_factorial_effects"],
            },
        )
        db.commit()
        db_id = int(row["id"])

    print(json.dumps({
        "db_experiment_id": db_id,
        "report": str(OUT_JSON),
        "total_runs": len(runs),
        "yates_factorial_effects": final["yates_factorial_effects"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
