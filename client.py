"""Portable Python 3.12 stdlib CLI client for Synapse local task framework."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

import context_assembler
import workspace_iso

TERMINAL_STATUSES = frozenset({"review", "passed", "failed", "cancelled", "escalated"})
KINDS = ("auto", "plan", "code", "fix", "review", "docs")
EFFORTS = ("auto", "default", "none", "low", "medium", "high")
LAB_EFFORTS = ("default", "none", "low", "medium", "high", "all")
CONCISE_TASK_FIELDS = (
    "id",
    "status",
    "title",
    "kind",
    "effort",
    "selected",
    "project",
    "created",
    "ms",
    "tokens",
    "prompt_tokens",
    "cached_tokens",
    "error",
    "evidence",
    "lab",
    "parent",
    "reason",
    "strategy",
    "attempt_no",
    "fencing_token",
)
PROMPT_MAX_CHARS = 12000
CONTEXT_MAX_CHARS = 36000
EVIDENCE_MAX_CHARS = 4000
CHECKS_MAX_CHARS = 1500
SUMMARY_OUTPUT_CHARS = 2200

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SENSITIVE_FLAGS = frozenset({
    "--token",
    "--api-key",
    "--apikey",
    "--secret",
    "--password",
    "--passwd",
    "--pwd",
    "--auth",
    "--authorization",
    "--bearer",
    "--cookie",
    "--credential",
    "--private-key",
})
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"(https?://)([^:\s/@]+):([^@\s/]+)@"), r"\1***:***@"),
    (
        re.compile(r"(?i)\b(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s\"']+)"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-+/=]{8,})"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
            r"client[_-]?secret|secret[_-]?key|password|passwd|pwd|cookie|credential)"
            r"(\s*[:=]\s*[\"']?)([^\s\"'&;,]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)


class ClientError(Exception):
    """Structured CLI error with process exit code."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _ensure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _dump_json(data: Any, *, compact: bool = False, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    text = (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if compact
        else json.dumps(data, ensure_ascii=False, indent=2)
    )
    print(text, file=target, flush=True)


def api_request(
    base_url: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Call Synapse loopback JSON API without system proxy interference."""
    url = base_url.rstrip("/") + path
    headers = {"Accept": "application/json"}
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raw_err = exc.read(4096).decode("utf-8", "replace").strip()
        detail = raw_err
        try:
            parsed = json.loads(raw_err)
            if isinstance(parsed, dict) and parsed.get("error"):
                detail = str(parsed["error"])
        except json.JSONDecodeError:
            pass
        raise ClientError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ClientError(
            f"无法连接 Synapse 服务 ({base_url})，请确认已启动 `python synapse.py serve --open`：{reason}"
        ) from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ClientError("Synapse 返回了无效的 JSON 响应") from exc
    if not isinstance(payload, dict):
        raise ClientError("Synapse 返回了非对象 JSON 响应")
    return payload


def _build_query_path(path: str, params: dict[str, Any]) -> str:
    clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    if not clean:
        return path
    return f"{path}?{urlencode(clean)}"


def api_download(
    base_url: str,
    path: str,
    timeout: float = 30.0,
) -> tuple[bytes, str, str]:
    """Download raw bytes (CSV/JSON export) from Synapse loopback API."""
    url = base_url.rstrip("/") + path
    req = Request(url, headers={"Accept": "*/*"}, method="GET")
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            disp = resp.headers.get("Content-Disposition", "")
            match = re.search(r'filename="?([^";]+)"?', disp)
            filename = match.group(1) if match else ""
            return raw, ctype, filename
    except HTTPError as exc:
        raw_err = exc.read(4096).decode("utf-8", "replace").strip()
        detail = raw_err
        try:
            parsed = json.loads(raw_err)
            if isinstance(parsed, dict) and parsed.get("error"):
                detail = str(parsed["error"])
        except json.JSONDecodeError:
            pass
        raise ClientError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ClientError(
            f"无法连接 Synapse 服务 ({base_url})，请确认已启动 `python synapse.py serve --open`：{reason}"
        ) from exc


def redact_secrets(text: str) -> str:
    """Strip ANSI codes and redact common secret/token patterns."""
    cleaned = _ANSI_RE.sub("", text)
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def redact_argv(argv: list[str]) -> list[str]:
    """Redact sensitive flag values and inline tokens from command argv."""
    result: list[str] = []
    hide_next = False
    for arg in argv:
        if hide_next:
            result.append("[REDACTED]")
            hide_next = False
            continue
        lower = arg.lower()
        if lower in _SENSITIVE_FLAGS:
            result.append(arg)
            hide_next = True
            continue
        if "=" in arg:
            flag, _, _ = arg.partition("=")
            if flag.lower() in _SENSITIVE_FLAGS:
                result.append(f"{flag}=[REDACTED]")
                continue
        result.append(redact_secrets(arg))
    return result


def _decode_partial(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _summarize_output(stdout: str, stderr: str, limit: int = SUMMARY_OUTPUT_CHARS) -> str:
    parts: list[str] = []
    out_clean = redact_secrets(stdout).strip()
    err_clean = redact_secrets(stderr).strip()
    if out_clean:
        parts.append("stdout:\n" + out_clean)
    if err_clean:
        parts.append("stderr:\n" + err_clean)
    combined = "\n".join(parts).strip()
    if not combined:
        return "(无输出)"
    if len(combined) <= limit:
        return combined
    head_len = limit // 3
    tail_len = limit - head_len - 24
    return f"{combined[:head_len]}\n... [已截断] ...\n{combined[-tail_len:]}"


def _read_text_file(path_str: str) -> str:
    path = Path(path_str)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClientError(f"无法读取文件 {path_str}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ClientError(f"文件不是有效的 UTF-8 文本 {path_str}: {exc}") from exc


def _concise_task(task: dict[str, Any]) -> dict[str, Any]:
    return {k: task[k] for k in CONCISE_TASK_FIELDS if k in task}


def _strip_bulky_context(task: dict[str, Any], *, keep_context: bool = False) -> dict[str, Any]:
    if keep_context or not isinstance(task, dict):
        return task
    cleaned = dict(task)
    ctx = cleaned.pop("context", None)
    if isinstance(ctx, str) and ctx and "context_chars" not in cleaned:
        cleaned["context_chars"] = len(ctx)
    return cleaned


def _wait_task(base_url: str, task_id: int, timeout: float, poll: float) -> dict[str, Any]:
    if timeout <= 0:
        raise ClientError("timeout 必须大于 0")
    interval = max(0.2, poll)
    deadline = time.monotonic() + timeout
    while True:
        task = api_request(base_url, f"/api/tasks/{task_id}")
        if task.get("status") in TERMINAL_STATUSES:
            return task
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ClientError(
                f"等待任务 #{task_id} 超时（{timeout:g}s），当前状态：{task.get('status')}",
                code=2,
            )
        time.sleep(min(interval, remaining))


def _wait_tasks(
    base_url: str,
    task_ids: list[int],
    timeout: float,
    poll: float,
) -> list[dict[str, Any]]:
    if timeout <= 0:
        raise ClientError("timeout 必须大于 0")
    interval = max(0.2, poll)
    deadline = time.monotonic() + timeout
    results: dict[int, dict[str, Any]] = {}
    pending = list(task_ids)
    while pending:
        still_pending: list[int] = []
        for task_id in pending:
            task = api_request(base_url, f"/api/tasks/{task_id}")
            if task.get("status") in TERMINAL_STATUSES:
                results[task_id] = task
            else:
                still_pending.append(task_id)
        pending = still_pending
        if not pending:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ClientError(
                f"等待任务超时（{timeout:g}s），未完成：{pending}",
                code=2,
            )
        time.sleep(min(interval, remaining))
    return [results[tid] for tid in task_ids]


def _build_prompt_and_context(args: argparse.Namespace) -> tuple[str, str, list[str]]:
    base_prompt = ""
    if args.prompt == "-" or args.stdin:
        base_prompt = sys.stdin.read()
    elif args.prompt is not None:
        base_prompt = args.prompt
    elif not args.files and not sys.stdin.isatty():
        base_prompt = sys.stdin.read()

    files: list[str] = list(args.files or [])
    if not base_prompt.strip() and files:
        base_prompt = _read_text_file(files[0])
        files = files[1:]

    target_fns = [t.strip() for t in (getattr(args, "target_fns", None) or []) if t.strip()]
    try:
        shared_context, meta = context_assembler.assemble_files(
            files,
            target_functions=target_fns,
            base_dir=Path.cwd(),
            max_chars=CONTEXT_MAX_CHARS,
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise ClientError(f"无法读取附带文件：{exc}") from exc

    prompt = base_prompt.strip()
    if not prompt:
        raise ClientError("请提供任务内容（位置参数、--file 或标准输入）")
    if len(prompt) > PROMPT_MAX_CHARS:
        raise ClientError(
            f"任务内容长度为 {len(prompt)} 字符，超过上限 {PROMPT_MAX_CHARS} 字符，请精简或拆分任务"
        )
    return prompt, shared_context, meta["files"]


def _resolve_evidence(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if args.evidence_pos:
        parts.append(args.evidence_pos)
    if args.evidence:
        parts.append(args.evidence)
    if args.evidence_file:
        parts.append(_read_text_file(args.evidence_file))
    evidence = "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    if not evidence:
        raise ClientError("必须提供非空的验收依据（位置参数、--evidence 或 --evidence-file）")
    if len(evidence) > EVIDENCE_MAX_CHARS:
        raise ClientError(f"验收依据长度 {len(evidence)} 超过上限 {EVIDENCE_MAX_CHARS} 字符")
    return evidence


def _cmd_status(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    state = api_request(base_url, "/api/state")
    tasks = state.get("tasks", [])
    if not isinstance(tasks, list):
        tasks = []
    counts: dict[str, int] = {}
    for item in tasks:
        st = str(item.get("status", "unknown"))
        counts[st] = counts.get(st, 0) + 1
    filtered = tasks
    if args.status:
        filtered = [t for t in filtered if t.get("status") == args.status]
    if args.project:
        filtered = [t for t in filtered if t.get("project") == args.project]
    if args.limit > 0:
        filtered = filtered[: args.limit]
    if args.brief:
        keys = ("id", "project", "title", "status", "selected")
        payload = {
            "model": state.get("model"), "jev": state.get("jev"),
            "pool_mode": state.get("pool_mode", "single"),
            "strategy_mode": state.get("strategy_mode", "LOCAL_FIRST"),
            "escalations_open": int(state.get("escalations_open") or 0),
            "counts": counts,
            "tasks": [{k: t.get(k) for k in keys} for t in filtered],
        }
        if state.get("pool_mode") == "pool" and isinstance(state.get("workers"), list):
            payload["workers"] = [
                {k: w.get(k) for k in ("id", "name", "online", "enabled", "active", "concurrency", "context", "daily_tokens", "daily_budget", "cooldown")}
                for w in state["workers"]
            ]
        if isinstance(state.get("scheduler"), dict):
            sched = state["scheduler"]
            payload["scheduler"] = {
                k: sched.get(k) for k in (
                    "mode", "judge", "ready", "active", "cooldown", "calls", "used",
                    "fallback", "failures", "hits", "artifact_hits", "cache_reorders",
                    "artifacts", "prompt_tokens", "cached_tokens", "cache_samples"
                ) if k in sched
            }
        return 0, payload
    result = {
        "model": state.get("model"),
        "jev": bool(state.get("jev", False)),
        "pool_mode": state.get("pool_mode", "single"),
        "strategy_mode": state.get("strategy_mode", "LOCAL_FIRST"),
        "local_only_projects": state.get("local_only_projects", []),
        "escalations_open": int(state.get("escalations_open") or 0),
        "workers": state.get("workers", []),
        "counts": counts,
        "total_tasks": len(tasks),
        "profiles": state.get("profiles", []),
        "tasks": [_concise_task(t) for t in filtered],
    }
    if isinstance(state.get("scheduler"), dict):
        result["scheduler"] = state["scheduler"]
    if isinstance(state.get("solver"), dict):
        result["solver"] = state["solver"]
    if isinstance(state.get("buffer"), dict):
        result["buffer"] = state["buffer"]
    return 0, result


def _cmd_submit(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    prompt, shared_context, read_files = _build_prompt_and_context(args)
    checks = "\n".join(c.strip() for c in (args.checks or []) if c.strip())
    if len(checks) > CHECKS_MAX_CHARS:
        raise ClientError(f"checks 长度 {len(checks)} 超过上限 {CHECKS_MAX_CHARS} 字符")
    project = (args.project if args.project is not None else Path.cwd().name) or "默认项目"
    write_files = [w.strip() for w in (args.write_files or []) if w.strip()]
    depends_on = list(args.depends_on or [])
    target_function = ",".join(t.strip() for t in (args.target_fns or []) if t.strip())
    payload: dict[str, Any] = {
        "prompt": prompt,
        "context": shared_context,
        "project": project,
        "title": args.title or "",
        "kind": args.kind,
        "effort": args.effort,
        "checks": checks,
        "priority": args.priority,
        "no_cache": bool(args.no_cache),
        "read_files": read_files,
        "write_files": write_files,
        "target_function": target_function,
        "depends_on": depends_on,
        "test_command": args.test_cmd or "",
        "preferred_worker": args.worker or "",
    }
    if args.parent is not None:
        payload["parent"] = args.parent
    if getattr(args, "mode", None):
        payload["mode"] = args.mode
    task = api_request(base_url, "/api/tasks", payload)
    if args.wait is not None:
        task = _wait_task(base_url, int(task["id"]), args.wait, args.poll)
    return 0, _strip_bulky_context(task)


def _cmd_lab(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    effort = args.effort_opt or args.effort_pos or "low"
    result = api_request(base_url, "/api/lab", {"effort": effort})
    ids = [int(i) for i in result.get("ids", [])]
    if args.wait is not None and ids:
        tasks = _wait_tasks(base_url, ids, args.wait, args.poll)
        return 0, {"ids": ids, "tasks": [_concise_task(t) for t in tasks]}
    return 0, {"ids": ids}


def _cmd_show(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    task = api_request(base_url, f"/api/tasks/{args.id}")
    return 0, _strip_bulky_context(task, keep_context=bool(args.full))


def _cmd_wait(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    if len(args.ids) == 1:
        return 0, _strip_bulky_context(_wait_task(base_url, args.ids[0], args.timeout, args.poll))
    tasks = _wait_tasks(base_url, args.ids, args.timeout, args.poll)
    return 0, {"tasks": [_strip_bulky_context(t) for t in tasks]}


def _cmd_verdict(
    args: argparse.Namespace,
    base_url: str,
    action: str,
) -> tuple[int, dict[str, Any]]:
    evidence = _resolve_evidence(args)
    task = api_request(base_url, f"/api/tasks/{args.id}/{action}", {"evidence": evidence})
    return 0, _strip_bulky_context(task)


def _cmd_retry(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    task = api_request(base_url, f"/api/tasks/{args.id}/retry", {})
    if args.wait is not None:
        task = _wait_task(base_url, int(task["id"]), args.wait, args.poll)
    return 0, _strip_bulky_context(task)


def _cmd_cancel(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    task = api_request(base_url, f"/api/tasks/{args.id}/cancel", {})
    return 0, _strip_bulky_context(task)


def _cmd_verify(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    argv = args.cmd
    if not argv:
        raise ClientError("用法: verify ID [--timeout 秒] [--note 备注] -- <本地测试命令参数...>")
    if args.timeout <= 0:
        raise ClientError("timeout 必须大于 0")

    task = api_request(base_url, f"/api/tasks/{args.id}")
    if task.get("status") != "review":
        raise ClientError(
            f"任务 #{args.id} 当前状态为 {task.get('status')}，仅 review 状态允许执行 verify"
        )

    cwd = Path.cwd()
    safe_argv = redact_argv(argv)
    cmd_display = " ".join(shlex.quote(a) for a in safe_argv)
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    stdout = ""
    stderr = ""
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            shell=False,
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("SYNAPSE_KEY_")},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
        exit_code = completed.returncode
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = _decode_partial(exc.stdout)
        stderr = _decode_partial(exc.stderr)
    except OSError as exc:
        raise ClientError(f"无法启动本地验证命令 {argv[0]!r}: {exc}") from exc

    duration_ms = round((time.monotonic() - started) * 1000)
    passed = (not timed_out) and exit_code == 0
    action = "approve" if passed else "reject"
    verdict_label = (
        f"timeout={args.timeout:g}s" if timed_out else f"exit={exit_code}"
    )
    header_lines = [
        f"verify {verdict_label} ({duration_ms}ms) cwd={cwd.name}",
        f"cmd: {cmd_display}",
    ]
    if args.note:
        header_lines.append(f"note: {redact_secrets(args.note.strip())}")
    header = "\n".join(header_lines)
    budget = max(200, EVIDENCE_MAX_CHARS - len(header) - 2)
    summary = _summarize_output(stdout, stderr, limit=min(SUMMARY_OUTPUT_CHARS, budget))
    evidence = f"{header}\n{summary}"[:EVIDENCE_MAX_CHARS]

    updated = api_request(base_url, f"/api/tasks/{args.id}/{action}", {"evidence": evidence})
    return (0 if passed else 1), {
        "ok": passed,
        "action": action,
        "task": _strip_bulky_context(updated),
        "verification": {
            "command": safe_argv,
            "cwd": str(cwd),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "evidence": evidence,
        },
    }


def _cmd_worktree(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo = Path(args.repo or Path.cwd()).resolve()
    try:
        if args.wt_action == "create":
            return 0, workspace_iso.create_worktree(repo, args.id, base_ref=args.base)
        if args.wt_action == "test":
            wt = workspace_iso.worktree_path(repo, args.id)
            res = workspace_iso.run_tests(wt, args.test_cmd, timeout=args.timeout)
            return (0 if res["ok"] else 1), res
        if args.wt_action == "merge":
            return 0, workspace_iso.merge_worktree(repo, args.id, commit_message=args.message)
        if args.wt_action == "clean":
            return 0, workspace_iso.cleanup_worktree(repo, args.id, delete_branch=not args.keep_branch)
        raise ClientError(f"未知 worktree 子命令：{args.wt_action}")
    except (ValueError, RuntimeError, OSError) as exc:
        raise ClientError(str(exc)) from exc


def _cmd_analytics(args: argparse.Namespace, base_url: str) -> tuple[int, Any]:
    params: dict[str, Any] = {}
    for attr in ("project", "days", "model", "kind", "strategy", "experiment"):
        val = getattr(args, attr, None)
        if val is not None and str(val).strip():
            params[attr] = val
    if args.export:
        params["format"] = args.export
        raw, _, filename = api_download(base_url, _build_query_path("/api/analytics/export", params))
        if args.out:
            out_path = Path(args.out)
            try:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(raw)
            except OSError as exc:
                raise ClientError(f"无法写入导出文件 {out_path}: {exc}") from exc
            return 0, {
                "ok": True,
                "format": args.export,
                "path": str(out_path),
                "bytes": len(raw),
                "filename": filename or out_path.name,
            }
        if args.export == "json":
            try:
                return 0, json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ClientError(f"导出 JSON 解析失败：{exc}") from exc
        return 0, {"_raw_text": raw.decode("utf-8-sig", "replace")}
    return 0, api_request(base_url, _build_query_path("/api/analytics", params))


def _cmd_escalations(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    act = getattr(args, "esc_action", None) or "list"
    if act == "list":
        params = {
            "status": getattr(args, "status", None),
            "project": getattr(args, "project", None),
            "limit": getattr(args, "limit", None),
        }
        return 0, api_request(base_url, _build_query_path("/api/escalations", params))
    if act == "resolve":
        body = {
            "resolution": args.resolution,
            "status": args.status,
            "resume_tasks": bool(args.resume_tasks),
        }
        return 0, api_request(base_url, f"/api/escalations/{args.id}/resolve", body)
    raise ClientError(f"未知 escalations 子命令：{act}")


def _cmd_plan(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    act = args.plan_action
    if act == "import":
        raw_text = sys.stdin.read() if args.file == "-" else _read_text_file(args.file)
        try:
            blueprint = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ClientError(f"规划文件不是有效的 JSON：{exc}") from exc
        if not isinstance(blueprint, dict):
            raise ClientError("规划蓝图 JSON 必须是对象")
        body = {
            "blueprint": blueprint,
            "supersede_previous": not bool(args.no_supersede),
            "close_open_requests": not bool(args.keep_open_requests),
        }
        return 0, api_request(base_url, "/api/plans/import", body)
    if act == "buffer":
        params = {
            "project": args.project,
            "target": args.target,
            "low_watermark": args.low_watermark,
        }
        return 0, api_request(base_url, _build_query_path("/api/plans/buffer", params))
    if act == "list":
        params = {
            "project": args.project,
            "status": args.status,
            "level": args.level,
        }
        return 0, api_request(base_url, _build_query_path("/api/plans", params))
    if act == "replenish":
        project = (args.project if args.project is not None else Path.cwd().name) or "默认项目"
        body: dict[str, Any] = {
            "project": project,
            "target": args.target,
            "low_watermark": args.low_watermark,
        }
        if args.reason:
            body["reason"] = args.reason
        return 0, api_request(base_url, "/api/plans/replenish", body)
    raise ClientError(f"未知 plan 子命令：{act}")


def _cmd_adr(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    act = getattr(args, "adr_action", None) or "list"
    if act == "list":
        params = {
            "project": getattr(args, "project", None),
            "limit": getattr(args, "limit", None),
        }
        return 0, api_request(base_url, _build_query_path("/api/adrs", params))
    if act == "add":
        project = (args.project if args.project is not None else Path.cwd().name) or "默认项目"
        body = {
            "project": project,
            "version": args.version or "v1",
            "title": args.title,
            "decision": args.decision,
            "rationale": args.rationale or "",
            "alternatives": args.alternatives or "",
            "revisit_when": args.revisit_when or "",
        }
        return 0, api_request(base_url, "/api/adrs", body)
    raise ClientError(f"未知 adr 子命令：{act}")


def _cmd_recover(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    body = {
        "prune_orphans": bool(args.prune_orphans),
        "interrupted_action": args.interrupted_action,
    }
    return 0, api_request(base_url, "/api/recovery/run", body)


def _cmd_invalidate(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    files = [f.strip() for f in (args.files or []) if f and f.strip()]
    if not files:
        raise ClientError("请至少通过 --file 指定一个变更文件")
    body: dict[str, Any] = {
        "changed_files": files,
        "apply": bool(args.apply),
    }
    if args.project:
        body["project"] = args.project
    if args.reason:
        body["reason"] = args.reason
    return 0, api_request(base_url, "/api/recovery/invalidate", body)


def _cmd_pause(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    body = {"reason": args.reason} if args.reason else {}
    task = api_request(base_url, f"/api/tasks/{args.id}/pause", body)
    return 0, _strip_bulky_context(task)


def _cmd_resume(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    body = {"reason": args.reason} if args.reason else {}
    task = api_request(base_url, f"/api/tasks/{args.id}/resume", body)
    return 0, _strip_bulky_context(task)


def _cmd_solve(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {}
    if args.mode:
        body["strategy_mode"] = args.mode
    result = api_request(base_url, f"/api/tasks/{args.id}/solve", body)
    if args.wait is not None and result.get("solver_action") == "retry" and result.get("id"):
        waited = _wait_task(base_url, int(result["id"]), args.wait, args.poll)
        result["task"] = _strip_bulky_context(waited)
        result["status"] = waited.get("status", result.get("status"))
        return 0, _strip_bulky_context(result)
    if isinstance(result.get("task"), dict):
        result["task"] = _strip_bulky_context(result["task"])
    return 0, _strip_bulky_context(result)


def _cmd_alpha(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    action = args.alpha_action or "settings"
    if action == "settings":
        patch: dict[str, Any] = {}
        if args.alias is not None:
            patch["tester_alias"] = args.alias
        if getattr(args, "upload_url", None) is not None:
            patch["upload_url"] = args.upload_url
        if args.enable:
            patch["collection_enabled"] = True
        elif args.disable:
            patch["collection_enabled"] = False
        if patch:
            return 0, api_request(base_url, "/api/alpha/settings", patch)
        return 0, api_request(base_url, "/api/alpha/settings")
    if action == "clear":
        return 0, api_request(base_url, "/api/alpha/clear", {"include_experiments": bool(args.include_experiments)})
    body: dict[str, Any] = {"incremental": bool(args.incremental)}
    if args.categories:
        body["categories"] = [c.strip() for c in args.categories.split(",") if c.strip()]
    if args.project:
        body["project"] = args.project
    if args.days is not None:
        body["days"] = args.days
    if args.experiment:
        body["experiment"] = args.experiment
    if action == "preview":
        return 0, api_request(base_url, "/api/alpha/preview", body)
    if action == "upload":
        if not args.confirm:
            raise ClientError("必须显式传入 --confirm 表示同意手动上传脱敏实验包（先运行 alpha preview 核对内容）")
        body["explicit_consent"] = True
        if args.upload_url:
            body["upload_url"] = args.upload_url
        if args.token:
            body["upload_token"] = args.token
        return 0, api_request(base_url, "/api/alpha/upload", body, timeout=45.0)
    if action == "export":
        url = base_url.rstrip("/") + "/api/alpha/export"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=30.0) as resp:
                raw = resp.read()
                disp = resp.headers.get("Content-Disposition") or ""
        except HTTPError as exc:
            raise ClientError(f"HTTP {exc.code}: {exc.read(4096).decode('utf-8', 'replace')}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ClientError(f"无法连接 Synapse 服务 ({base_url})：{exc}") from exc
        m = re.search(r'filename="?([^";]+)"?', disp)
        filename = m.group(1) if m else "synapse-alpha-export.zip"
        out_path = Path(args.out) if args.out else Path(filename)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)
        return 0, {"ok": True, "path": str(out_path.resolve()), "filename": filename, "bytes": len(raw)}
    raise ClientError(f"未知 alpha 子命令：{action}")


def _cmd_research(args: argparse.Namespace, base_url: str) -> tuple[int, dict[str, Any]]:
    import base64

    action = args.research_action or "packages"
    if action == "import":
        results = []
        for raw_p in args.files:
            p = Path(raw_p)
            if not p.is_file():
                raise ClientError(f"文件不存在：{p}")
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            res = api_request(
                base_url,
                "/api/research/import",
                {"filename": p.name, "content_base64": b64},
                timeout=30.0,
            )
            results.append({"file": p.name, **res})
        return 0, {"ok": True, "imported": results}
    if action == "packages":
        q = urlencode({k: v for k, v in (("install_id", args.install_id),) if v})
        return 0, api_request(base_url, f"/api/research/packages?{q}" if q else "/api/research/packages")
    if action == "analyze":
        params = {}
        for key in ("install_id", "gpu", "model", "framework_version", "kind", "scheduling_mode", "experiment"):
            val = getattr(args, key, None)
            if val:
                params[key] = val
        q = urlencode(params)
        return 0, api_request(base_url, f"/api/research/analytics?{q}" if q else "/api/research/analytics")
    if action == "delete":
        body = {}
        if args.package_id:
            body["package_id"] = args.package_id
        elif args.install_id:
            body["install_id"] = args.install_id
        elif args.experiment:
            body["experiment"] = args.experiment
        else:
            raise ClientError("请指定 --package-id、--install-id 或 --experiment")
        return 0, api_request(base_url, "/api/research/delete", body)
    raise ClientError(f"未知 research 子命令：{action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synapse.py",
        description="Synapse 本地任务框架 CLI 客户端（输出 UTF-8 JSON）",
    )
    parser.add_argument("--url", help="覆盖 Synapse 服务地址（默认 http://127.0.0.1:8787）")
    parser.add_argument("--compact", action="store_true", help="输出紧凑单行 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="查看模型状态、能力画像与任务摘要（省略 prompt/output）")
    p_status.add_argument("--brief", action="store_true", help="仅返回模型、队列计数和简短的任务列表")
    p_status.add_argument(
        "--status",
        choices=("queued", "running", "review", "passed", "failed", "cancelled", "paused", "escalated"),
        help="按状态过滤任务",
    )
    p_status.add_argument("--project", help="按项目名过滤任务")
    p_status.add_argument("--limit", type=int, default=30, help="最多显示任务数，0 表示全部（默认 30）")

    p_submit = sub.add_parser("submit", help="提交新任务到 Synapse")
    p_submit.add_argument("prompt", nargs="?", help="任务内容；传 '-' 从标准输入读取")
    p_submit.add_argument(
        "-f",
        "--file",
        "--read-file",
        dest="files",
        action="append",
        help="读取文件作为精准上下文（支持 path:start-end 行范围；配合 --target-fn 做 AST 提取）",
    )
    p_submit.add_argument("--write-file", dest="write_files", action="append", help="声明任务将写入的文件路径（用于并发写冲突隔离）")
    p_submit.add_argument("--target-fn", dest="target_fns", action="append", help="指定目标函数/类名，对 Python 文件自动做 AST 骨架+精确实现提取")
    p_submit.add_argument("--depends-on", dest="depends_on", type=int, action="append", help="前置依赖任务 ID（全部通过后才可调度）")
    p_submit.add_argument("--test-cmd", help="任务契约测试命令说明")
    p_submit.add_argument("--worker", help="指定执行 Worker ID（默认按池/主配置自动选择）")
    p_submit.add_argument("--stdin", action="store_true", help="从标准输入读取任务内容")
    p_submit.add_argument("--project", help="项目名（默认当前目录名）")
    p_submit.add_argument("--title", help="任务标题")
    p_submit.add_argument("--kind", choices=KINDS, default="auto", help="任务类型（默认 auto）")
    p_submit.add_argument("--effort", choices=EFFORTS, default="auto", help="推理强度（默认 auto）")
    p_submit.add_argument(
        "--mode",
        choices=("async", "sync", "rules", "jev_only", "direct"),
        help="实验性单任务编排模式覆盖（direct=无中间层直连，rules=仅Python，jev_only=仅Jev，async/sync=完整混合）",
    )
    p_submit.add_argument("--priority", type=int, default=0, help="任务优先级（-5 至 10，默认 0，越大越优先）")
    p_submit.add_argument("--no-cache", action="store_true", help="跳过工程结果缓存，强制调用模型重新生成")
    p_submit.add_argument("--parent", type=int, help="上游任务 ID，自动附带其产出与验收反馈")
    p_submit.add_argument(
        "--check",
        dest="checks",
        action="append",
        help="输出必须逐字包含的字符串（可重复指定）",
    )
    p_submit.add_argument(
        "--wait",
        nargs="?",
        const=300.0,
        type=float,
        help="提交后等待任务完成，可选超时秒数（默认 300）",
    )
    p_submit.add_argument("--poll", type=float, default=1.5, help="轮询间隔秒数（默认 1.5）")

    p_lab = sub.add_parser("lab", help="运行内置能力评估基准任务")
    p_lab.add_argument("effort_pos", nargs="?", choices=LAB_EFFORTS, help="推理强度（默认 low）")
    p_lab.add_argument("--effort", dest="effort_opt", choices=LAB_EFFORTS, help="推理强度")
    p_lab.add_argument(
        "--wait",
        nargs="?",
        const=600.0,
        type=float,
        help="等待所有评估任务完成，可选超时秒数（默认 600）",
    )
    p_lab.add_argument("--poll", type=float, default=2.0, help="轮询间隔秒数（默认 2.0）")

    p_show = sub.add_parser("show", help="查看单个任务完整详情（默认省略大体积附带源码 context，加 --full 显示）")
    p_show.add_argument("id", type=int, help="任务 ID")
    p_show.add_argument("--full", action="store_true", help="包含完整附带文件 context 原文")

    p_wait = sub.add_parser("wait", help="等待一个或多个任务结束（review/passed/failed/cancelled）")
    p_wait.add_argument("ids", type=int, nargs="+", help="任务 ID")
    p_wait.add_argument("--timeout", type=float, default=300.0, help="超时秒数（默认 300）")
    p_wait.add_argument("--poll", type=float, default=1.5, help="轮询间隔秒数（默认 1.5）")

    for name, help_text in (
        ("approve", "验收通过 review 状态任务并记录依据"),
        ("reject", "驳回 review 状态任务并记录依据"),
    ):
        p_act = sub.add_parser(name, help=help_text)
        p_act.add_argument("id", type=int, help="任务 ID")
        p_act.add_argument("evidence_pos", nargs="?", help="验收依据")
        p_act.add_argument("-e", "--evidence", help="验收依据文本")
        p_act.add_argument("--evidence-file", help="从 UTF-8 文件读取验收依据")

    p_retry = sub.add_parser("retry", help="重试 failed 或 cancelled 状态任务（返回新任务 ID）")
    p_retry.add_argument("id", type=int, help="任务 ID")
    p_retry.add_argument(
        "--wait",
        nargs="?",
        const=300.0,
        type=float,
        help="重试后等待新任务完成，可选超时秒数（默认 300）",
    )
    p_retry.add_argument("--poll", type=float, default=1.5, help="轮询间隔秒数（默认 1.5）")

    p_cancel = sub.add_parser("cancel", help="取消 queued 或 running 状态任务")
    p_cancel.add_argument("id", type=int, help="任务 ID")

    p_verify = sub.add_parser(
        "verify",
        help="对 review 状态任务运行显式指定的本地测试命令，并按退出码自动 approve/reject",
    )
    p_verify.add_argument("id", type=int, help="任务 ID（必须处于 review 状态）")
    p_verify.add_argument("--timeout", type=float, default=120.0, help="测试命令超时秒数（默认 120）")
    p_verify.add_argument("--note", help="附加到验收依据中的说明")
    p_verify.epilog = "使用 -- <命令参数...> 传入本地测试命令"

    p_wt = sub.add_parser("worktree", help="管理任务的 Git Worktree 隔离工作区")
    p_wt.add_argument("wt_action", choices=("create", "test", "merge", "clean"), help="操作类型")
    p_wt.add_argument("id", type=int, help="任务 ID")
    p_wt.add_argument("--repo", help="目标 Git 仓库目录（默认当前目录）")
    p_wt.add_argument("--base", default="HEAD", help="create 时的基准引用（默认 HEAD）")
    p_wt.add_argument("--test-cmd", default="python -m unittest", help="test 时运行的命令")
    p_wt.add_argument("--timeout", type=float, default=120.0, help="test 超时秒数")
    p_wt.add_argument("--message", help="merge 时的提交说明")
    p_wt.add_argument("--keep-branch", action="store_true", help="clean 时保留临时分支")

    p_ana = sub.add_parser("analytics", help="查看 8 维实测指标、建议与脱敏导出")
    p_ana.add_argument("--project", help="按项目名筛选")
    p_ana.add_argument("--days", type=int, help="近 N 天窗口")
    p_ana.add_argument("--model", help="按模型名筛选")
    p_ana.add_argument("--kind", choices=KINDS[1:], help="按任务类型筛选")
    p_ana.add_argument("--strategy", help="按求解策略筛选")
    p_ana.add_argument("--experiment", help="按实验名筛选")
    p_ana.add_argument("--export", choices=("csv", "json"), help="脱敏导出格式（csv 或 json）")
    p_ana.add_argument("--out", help="导出文件写入路径（与 --export 配合）")

    p_esc = sub.add_parser("escalations", help="查看或处理高阶 AI 升级求助工单")
    esc_sub = p_esc.add_subparsers(dest="esc_action")
    p_esc_list = esc_sub.add_parser("list", help="列出升级工单")
    p_esc_list.add_argument("--status", choices=("open", "resolved", "dismissed"), help="按状态筛选")
    p_esc_list.add_argument("--project", help="按项目名筛选")
    p_esc_list.add_argument("--limit", type=int, default=50, help="最多返回条数（默认 50）")
    p_esc_res = esc_sub.add_parser("resolve", help="标记升级工单已解决并记录指引")
    p_esc_res.add_argument("id", type=int, help="升级工单 ID")
    p_esc_res.add_argument("--resolution", required=True, help="处理结论或架构师指引")
    p_esc_res.add_argument("--status", choices=("resolved", "dismissed"), default="resolved", help="目标状态（默认 resolved）")
    p_esc_res.add_argument("--resume-tasks", action="store_true", help="同时将被升级任务恢复入队")

    p_plan = sub.add_parser("plan", help="轻量规划蓝图导入、缓冲区监控与滚动补料")
    plan_sub = p_plan.add_subparsers(dest="plan_action", required=True)
    p_plan_imp = plan_sub.add_parser("import", help="校验并原子导入规划蓝图 JSON 文件（传 '-' 从标准输入读取）")
    p_plan_imp.add_argument("file", help="规划蓝图 JSON 文件路径或 '-'")
    p_plan_imp.add_argument("--no-supersede", action="store_true", help="不自动替代同项目同层级既有 active 规划")
    p_plan_imp.add_argument("--keep-open-requests", action="store_true", help="不自动关闭该项目的 open 补料请求")
    p_plan_buf = plan_sub.add_parser("buffer", help="查看就绪/阻塞任务缓冲区健康状态")
    p_plan_buf.add_argument("--project", help="按项目名筛选")
    p_plan_buf.add_argument("--target", type=int, default=10, help="目标缓冲区大小（默认 10）")
    p_plan_buf.add_argument("--low-watermark", type=int, default=3, help="补料低水位线（默认 3）")
    p_plan_list = plan_sub.add_parser("list", help="列出规划版本与补料请求")
    p_plan_list.add_argument("--project", help="按项目名筛选")
    p_plan_list.add_argument("--status", help="按状态筛选")
    p_plan_list.add_argument("--level", choices=("L0", "L1", "L2", "L3"), help="按层级筛选")
    p_plan_rep = plan_sub.add_parser("replenish", help="检查缓冲区并生成去重的滚动补料请求")
    p_plan_rep.add_argument("--project", help="项目名（默认当前目录名）")
    p_plan_rep.add_argument("--target", type=int, default=10, help="目标缓冲区大小（默认 10）")
    p_plan_rep.add_argument("--low-watermark", type=int, default=3, help="补料低水位线（默认 3）")
    p_plan_rep.add_argument("--reason", help="补料触发原因说明")

    p_adr = sub.add_parser("adr", help="管理轻量架构决策记录（ADR）")
    adr_sub = p_adr.add_subparsers(dest="adr_action")
    p_adr_list = adr_sub.add_parser("list", help="列出架构决策记录")
    p_adr_list.add_argument("--project", help="按项目名筛选")
    p_adr_list.add_argument("--limit", type=int, default=100, help="最多返回条数（默认 100）")
    p_adr_add = adr_sub.add_parser("add", help="新增一条架构决策记录")
    p_adr_add.add_argument("--project", help="项目名（默认当前目录名）")
    p_adr_add.add_argument("--version", default="v1", help="架构版本（默认 v1）")
    p_adr_add.add_argument("--title", required=True, help="ADR 标题")
    p_adr_add.add_argument("--decision", required=True, help="最终决策内容")
    p_adr_add.add_argument("--rationale", default="", help="决策依据")
    p_adr_add.add_argument("--alternatives", default="", help="备选方案与取舍")
    p_adr_add.add_argument("--revisit-when", dest="revisit_when", default="", help="复审触发条件")

    p_rec = sub.add_parser("recover", help="运行中断恢复、孤儿 worktree 检测/清理与重复提交检查")
    p_rec.add_argument("--prune-orphans", action="store_true", help="自动清理终态或缺失任务的孤儿 worktree")
    p_rec.add_argument("--interrupted-action", choices=("failed", "queued", "auto"), default="failed", help="中断运行任务处理方式（默认 failed）")

    p_inv = sub.add_parser("invalidate", help="架构/接口变更影响面分析与按需暂停")
    p_inv.add_argument("-f", "--file", dest="files", action="append", required=True, help="变更文件路径（可重复指定）")
    p_inv.add_argument("--apply", action="store_true", help="将受影响排队任务标记为 paused")
    p_inv.add_argument("--project", help="仅限指定项目")
    p_inv.add_argument("--reason", help="暂停说明")

    p_pause = sub.add_parser("pause", help="暂停 queued 状态任务")
    p_pause.add_argument("id", type=int, help="任务 ID")
    p_pause.add_argument("--reason", help="暂停原因")

    p_resume = sub.add_parser("resume", help="恢复 paused 或 escalated 状态任务入队")
    p_resume.add_argument("id", type=int, help="任务 ID")
    p_resume.add_argument("--reason", help="恢复说明")

    p_solve = sub.add_parser("solve", help="对 failed/review 状态任务运行 Solver 策略切换或升级求助")
    p_solve.add_argument("id", type=int, help="任务 ID")
    p_solve.add_argument("--mode", choices=("LOCAL_FIRST", "BALANCED", "FAST"), help="临时指定运行策略模式")
    p_solve.add_argument(
        "--wait",
        nargs="?",
        const=300.0,
        type=float,
        help="若生成重试子任务，等待其完成（默认 300s）",
    )
    p_solve.add_argument("--poll", type=float, default=1.5, help="轮询间隔秒数（默认 1.5）")

    p_alpha = sub.add_parser("alpha", help="Alpha 测试者离线脱敏实验包管理（零自动上传）")
    alpha_sub = p_alpha.add_subparsers(dest="alpha_action")
    p_alpha_set = alpha_sub.add_parser("settings", help="查看或修改匿名测试者设置")
    p_alpha_set.add_argument("--alias", help="可选匿名测试者别名")
    p_alpha_set.add_argument("--upload-url", dest="upload_url", help="可选手动上传 HTTPS 地址（默认留空，需显式配置）")
    p_alpha_set.add_argument("--enable", action="store_true", help="启用本机遥测采集")
    p_alpha_set.add_argument("--disable", action="store_true", help="关闭本机遥测采集")
    for sub_name, sub_help in (
        ("preview", "预览待导出的脱敏记录计数与样例"),
        ("export", "导出脱敏 ZIP 实验包"),
        ("upload", "经明确同意后手动上传脱敏 ZIP 实验包至研究服务器（默认留空，需显式配置）"),
    ):
        p_a = alpha_sub.add_parser(sub_name, help=sub_help)
        p_a.add_argument("--categories", help="逗号分隔类别（summary,tasks,attempts,telemetry,experiments,escalations）")
        p_a.add_argument("--project", help="按项目名过滤")
        p_a.add_argument("--days", type=int, help="仅导出最近 N 天")
        p_a.add_argument("--experiment", help="按实验名过滤")
        p_a.add_argument("--incremental", action="store_true", help="仅导出自上次导出以来的新增记录")
        if sub_name == "export":
            p_a.add_argument("--out", help="输出 ZIP 文件路径")
        if sub_name == "upload":
            p_a.add_argument("--confirm", action="store_true", help="显式确认已预览脱敏内容并同意本次手动上传")
            p_a.add_argument("--upload-url", dest="upload_url", help="覆盖上传 HTTPS 地址（默认读取设置）")
            p_a.add_argument("--token", help="可选 Alpha 邀请上传令牌（Bearer）")
    p_alpha_clr = alpha_sub.add_parser("clear", help="删除本机已采集遥测数据（不删任务历史）")
    p_alpha_clr.add_argument("--include-experiments", action="store_true", help="同时清空 experiments 表")

    p_res = sub.add_parser("research", help="Research Mode 研究者端离线批量导入与横向分析")
    res_sub = p_res.add_subparsers(dest="research_action")
    p_res_imp = res_sub.add_parser("import", help="导入一个或多个测试者 ZIP 实验包至独立研究库")
    p_res_imp.add_argument("files", nargs="+", help="ZIP 实验包文件路径")
    p_res_pkg = res_sub.add_parser("packages", help="列出已导入的实验包")
    p_res_pkg.add_argument("--install-id", dest="install_id", help="按匿名 install_id 筛选")
    p_res_ana = res_sub.add_parser("analyze", help="离线横向分析已导入的多测试者数据")
    p_res_ana.add_argument("--install-id", dest="install_id")
    p_res_ana.add_argument("--gpu")
    p_res_ana.add_argument("--model")
    p_res_ana.add_argument("--framework-version", dest="framework_version")
    p_res_ana.add_argument("--kind", choices=KINDS[1:])
    p_res_ana.add_argument("--scheduling-mode", dest="scheduling_mode")
    p_res_ana.add_argument("--experiment")
    p_res_del = res_sub.add_parser("delete", help="从研究库删除指定包、测试者或实验数据")
    p_res_del.add_argument("--package-id", dest="package_id")
    p_res_del.add_argument("--install-id", dest="install_id")
    p_res_del.add_argument("--experiment")

    return parser


def main(argv: list[str], base_url: str) -> int:
    _ensure_utf8_streams()
    parser = build_parser()
    try:
        # argparse.REMAINDER would also swallow --timeout and --note after ID.
        split_at = argv.index("--") if "--" in argv else len(argv)
        args = parser.parse_args(argv[:split_at])
        if args.command == "verify":
            args.cmd = argv[split_at + 1:]
        elif split_at < len(argv):
            args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    target_url = (args.url or base_url).rstrip("/")
    try:
        if args.command == "status":
            code, payload = _cmd_status(args, target_url)
        elif args.command == "submit":
            code, payload = _cmd_submit(args, target_url)
        elif args.command == "lab":
            code, payload = _cmd_lab(args, target_url)
        elif args.command == "show":
            code, payload = _cmd_show(args, target_url)
        elif args.command == "wait":
            code, payload = _cmd_wait(args, target_url)
        elif args.command == "approve":
            code, payload = _cmd_verdict(args, target_url, "approve")
        elif args.command == "reject":
            code, payload = _cmd_verdict(args, target_url, "reject")
        elif args.command == "retry":
            code, payload = _cmd_retry(args, target_url)
        elif args.command == "cancel":
            code, payload = _cmd_cancel(args, target_url)
        elif args.command == "verify":
            code, payload = _cmd_verify(args, target_url)
        elif args.command == "worktree":
            code, payload = _cmd_worktree(args)
        elif args.command == "analytics":
            code, payload = _cmd_analytics(args, target_url)
        elif args.command == "escalations":
            code, payload = _cmd_escalations(args, target_url)
        elif args.command == "plan":
            code, payload = _cmd_plan(args, target_url)
        elif args.command == "adr":
            code, payload = _cmd_adr(args, target_url)
        elif args.command == "recover":
            code, payload = _cmd_recover(args, target_url)
        elif args.command == "invalidate":
            code, payload = _cmd_invalidate(args, target_url)
        elif args.command == "pause":
            code, payload = _cmd_pause(args, target_url)
        elif args.command == "resume":
            code, payload = _cmd_resume(args, target_url)
        elif args.command == "solve":
            code, payload = _cmd_solve(args, target_url)
        elif args.command == "alpha":
            code, payload = _cmd_alpha(args, target_url)
        elif args.command == "research":
            code, payload = _cmd_research(args, target_url)
        else:
            raise ClientError(f"未知命令：{args.command}")
    except KeyboardInterrupt:
        _dump_json({"ok": False, "error": "已中断"}, compact=args.compact, stream=sys.stderr)
        return 130
    except ClientError as exc:
        _dump_json({"ok": False, "error": str(exc)}, compact=args.compact, stream=sys.stderr)
        return exc.code

    if isinstance(payload, dict) and "_raw_text" in payload and len(payload) == 1:
        print(payload["_raw_text"], end="", flush=True)
    else:
        _dump_json(payload, compact=args.compact)
    return code
