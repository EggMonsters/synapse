"""Synapse V2 lightweight solver engine, progress detector, loop guard, escalation queue, experience store and event log.

Pure Python 3.12 stdlib + SQLite only. Designed for clean integration into
engine.py, scheduler.py, synapse.py, and the Synapse Dashboard.
"""

import hashlib
import json
import re
from datetime import datetime, timezone

STRATEGY_MODES = ("LOCAL_FIRST", "BALANCED", "FAST")
DEFAULT_STRATEGY_MODE = "LOCAL_FIRST"

MODE_LABELS = {
    "LOCAL_FIRST": "本机优先（极限省费）",
    "BALANCED": "均衡模式（局部重试+按需兜底）",
    "FAST": "极速模式（优先高能力模型）",
}

_MODE_POLICIES = {
    "LOCAL_FIRST": {
        "mode": "LOCAL_FIRST",
        "max_local_attempts": 5,
        "prefer_local": True,
        "allow_remote_fallback": False,
        "high_end_budget_mode": "escalate_only",
    },
    "BALANCED": {
        "mode": "BALANCED",
        "max_local_attempts": 3,
        "prefer_local": True,
        "allow_remote_fallback": True,
        "high_end_budget_mode": "on_stall",
    },
    "FAST": {
        "mode": "FAST",
        "max_local_attempts": 1,
        "prefer_local": False,
        "allow_remote_fallback": True,
        "high_end_budget_mode": "prefer_high_end",
    },
}

STRATEGIES = (
    "direct",
    "plan_first",
    "test_first",
    "example_guided",
    "multi_candidate",
    "debug_loop",
    "decompose",
    "rollback_retry",
    "experience_reuse",
)

ESCALATION_LADDER = (
    "direct",
    "debug_loop",
    "plan_first",
    "example_guided",
    "rollback_retry",
    "decompose",
)

STRATEGY_LABELS = {
    "direct": "直接实现",
    "plan_first": "先规划再实现",
    "test_first": "测试驱动实现",
    "example_guided": "示例对照实现",
    "multi_candidate": "多方案择优",
    "debug_loop": "报错定向修复",
    "decompose": "任务拆分",
    "rollback_retry": "回滚换路重试",
    "experience_reuse": "复用历史经验",
}

_STRATEGY_DIRECTIVES = {
    "direct": (
        "【执行策略：直接实现】直接按需求与既有接口给出简洁、完整且可验证的实现或结论，"
        "严格满足全部必需检查项，避免无关改动。"
    ),
    "plan_first": (
        "【执行策略：先规划再实现】先用 3-5 行列出涉及的数据结构、边界条件与函数签名，"
        "确认无冲突后再输出完整实现或补丁。"
    ),
    "test_first": (
        "【执行策略：测试驱动】先梳理关键断言与边界用例（空输入、非法类型、临界值与异常路径），"
        "再按用例约束编写对应实现。"
    ),
    "example_guided": (
        "【执行策略：示例对照】严格参照给定源码中的命名风格、函数签名、返回值结构与异常处理模式，"
        "避免引入未声明的依赖或新协议。"
    ),
    "multi_candidate": (
        "【执行策略：多方案择优】先比较至少两种实现路径的边界风险与改动范围，"
        "仅输出最稳健、耦合最低的最终方案。"
    ),
    "debug_loop": (
        "【执行策略：报错定向修复】针对上一轮具体失败原因逐项定位根因，仅做最小精准修复并核对触发路径，"
        "禁止重复上一轮已失效的写法。"
    ),
    "decompose": (
        "【执行策略：任务拆分】当前任务单次直出风险较高。请勿强行输出大段未验证代码，"
        "改为先输出 `NEEDS_DECOMPOSITION` 并按依赖顺序列出 2-4 个可独立验证的子任务（含输入、目标文件与验收点）。"
    ),
    "rollback_retry": (
        "【执行策略：回滚换路重试】放弃上一轮可能引入偏差的思路，回到原始需求与干净基线，"
        "改用更直接、低耦合的实现路径重新作答。"
    ),
    "experience_reuse": (
        "【执行策略：复用历史经验】参考同项目同类问题的已验证解法，优先沿用成功策略与关键约束，"
        "同时核对当前上下文差异。"
    ),
}

ERROR_TYPES = (
    "syntax",
    "type_error",
    "import_error",
    "assertion",
    "missing_check",
    "timeout",
    "context_overflow",
    "needs_decomposition",
    "runtime",
    "empty_output",
    "unknown",
)

EVENT_LEVELS = ("debug", "info", "warn", "error")
EVENT_RETENTION = 500
ESCALATION_STATUSES = ("open", "resolved", "dismissed")

_EARLY_ERROR_STAGE = frozenset({"syntax", "import_error"})
_LATER_ERROR_STAGE = frozenset({"assertion", "runtime"})
_NON_PROGRESS_ERROR_TYPES = frozenset({"empty_output", "timeout", "context_overflow", "needs_decomposition"})

_FILE_HEADER_RE = re.compile(r"^---\s*文件:\s*(.+?)\s*---$", re.MULTILINE)
_TB_FILE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+([\w.<>]+))?')
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{4,}")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", re.IGNORECASE)
_TMP_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"']*\\Temp\\|/tmp/)[^\s\"']+")

_SIGNAL_LINE_RE = re.compile(
    r"^\s*(?:>\s*)?(?:\*\*)?(?:\[\s*)?(?:SIGNAL\s*[:：]\s*)?"
    r"(NEEDS_DECOMPOSITION|BLOCKED)"
    r"(?:\s*\])?(?:\*\*)?(?:\s*[:：\-—]\s*(.*))?$"
)
_SUBTASK_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s+|\d+[.)、]\s+|(?:SUBTASK|子任务)\s*\d*\s*[:：]\s*)(.+)$",
    re.IGNORECASE,
)
_REASON_LINE_RE = re.compile(r"^\s*(?:REASON|原因)\s*[:：]\s*(.+)$", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```([a-zA-Z0-9_+-]*)")
_CODE_LANGS = frozenset({
    "python", "py", "javascript", "js", "typescript", "ts", "java", "go",
    "rust", "c", "cpp", "csharp", "cs", "sh", "bash", "powershell", "ps1", "sql",
})

_EMPTY_OUTPUT_RE = re.compile(
    r"模型没有返回正文|输出为空|未返回正文|empty[ _-]?output|empty[ _-]?response|no output returned|blank output",
    re.IGNORECASE,
)
_MISSING_CHECK_RE = re.compile(
    r"缺少必需内容|missing[ _-]?check|missing required|未包含必需|检查项未通过",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(
    r"\bTimeoutError\b|timed?\s*out|deadline exceeded|命令超时|执行超时|决策超时|请求超时",
    re.IGNORECASE,
)
_BARE_TIMEOUT_RE = re.compile(r"超时")
_CONTEXT_OVERFLOW_RE = re.compile(
    r"context[ _-]?(?:length|window|overflow)|maximum context|too many tokens|max_tokens|"
    r"prompt is too long|token\s*上限|上下文超限|上下文溢出|超出上下文|finish_reason\s*[=:]\s*['\"]?length",
    re.IGNORECASE,
)
_NEEDS_DECOMP_RE = re.compile(
    r"\bNEEDS_DECOMPOSITION\b|需要拆分|建议拆分|请拆分任务|任务过大.*拆分",
    re.IGNORECASE,
)
_SYNTAX_RE = re.compile(
    r"\b(?:SyntaxError|IndentationError|TabError)\b|invalid syntax|unexpected EOF|语法错误|AST\s*解析失败",
    re.IGNORECASE,
)
_IMPORT_RE = re.compile(
    r"\b(?:ImportError|ModuleNotFoundError)\b|No module named|cannot import name|导入错误",
    re.IGNORECASE,
)
_TYPE_ERROR_RE = re.compile(
    r"\bTypeError\b|类型错误|Incompatible types|takes \d+ positional arguments?|missing \d+ required positional argument",
    re.IGNORECASE,
)
_ASSERTION_RE = re.compile(
    r"\bAssertionError\b|^\s*FAIL:|FAILED\s*\([^)]*failures=\d+|Assertion failed|断言失败|单元测试失败",
    re.IGNORECASE | re.MULTILINE,
)
_RUNTIME_RE = re.compile(
    r"\b(?:RuntimeError|ValueError|KeyError|IndexError|ZeroDivisionError|AttributeError|NameError|"
    r"OSError|FileNotFoundError|PermissionError|RecursionError|MemoryError|LookupError|"
    r"ArithmeticError|UnicodeError|UnicodeDecodeError|JSONDecodeError|ConnectionError|URLError)\b|"
    r"sqlite3\.\w*Error|Traceback \(most recent call last\)|HTTP\s+[45]\d\d|运行时错误|执行异常",
    re.IGNORECASE,
)


def now():
    """Return current UTC ISO-8601 timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def init(db):
    """Initialize Synapse V2 solver tables and lightweight indexes (idempotent)."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY,
            task_id INTEGER,
            attempt_no INTEGER,
            strategy TEXT,
            worker TEXT,
            model TEXT,
            revision TEXT,
            context_hash TEXT,
            error_type TEXT,
            error_hash TEXT,
            output_hash TEXT,
            checks_passed INTEGER,
            checks_total INTEGER,
            tests_passed INTEGER,
            tests_total INTEGER,
            ms INTEGER,
            tokens INTEGER,
            status TEXT,
            summary TEXT,
            created TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS escalations (
            id INTEGER PRIMARY KEY,
            fingerprint TEXT UNIQUE,
            project TEXT,
            cluster_key TEXT,
            task_ids TEXT,
            title TEXT,
            status TEXT DEFAULT 'open',
            report TEXT,
            resolution TEXT DEFAULT '',
            created TEXT,
            updated TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS experiences (
            id INTEGER PRIMARY KEY,
            project TEXT,
            kind TEXT,
            error_type TEXT,
            strategy TEXT,
            model TEXT,
            revision TEXT,
            successes INTEGER DEFAULT 1,
            failures INTEGER DEFAULT 0,
            note TEXT,
            updated TEXT,
            UNIQUE(project, kind, error_type, strategy, model, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY,
            ts TEXT,
            level TEXT,
            event_type TEXT,
            task_id INTEGER,
            worker TEXT,
            detail TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, attempt_no)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_escalations_status ON escalations(status, updated)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_experiences_lookup ON experiences(project, kind, error_type)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id)")


def _as_dict(obj):
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, int):
        return {"id": obj}
    return dict(obj)


def _parse_json_list(raw):
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except ValueError:
        return []


def _normalize_paths(raw):
    items = _parse_json_list(raw)
    out = []
    seen = set()
    for item in items:
        if not isinstance(item, str):
            continue
        norm = item.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    out.sort()
    return out


def _truncate(text, max_len):
    text = (text or "").strip()
    if max_len <= 0 or len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…" if max_len > 1 else "…"


def mode_policy(mode=DEFAULT_STRATEGY_MODE):
    """Return operating mode policy for LOCAL_FIRST, BALANCED, or FAST."""
    if mode is None or (isinstance(mode, str) and not mode.strip()):
        norm = DEFAULT_STRATEGY_MODE
    elif isinstance(mode, str):
        norm = mode.strip().upper()
    else:
        raise ValueError("运行模式必须是字符串")
    if norm not in _MODE_POLICIES:
        raise ValueError(f"无效的运行模式：{mode}，仅支持 {', '.join(STRATEGY_MODES)}")
    return dict(_MODE_POLICIES[norm])


def parse_worker_signal(output_text):
    """Detect structured worker signals (NEEDS_DECOMPOSITION, BLOCKED) and optional subtasks."""
    result = {
        "signal": "",
        "needs_decomposition": False,
        "blocked": False,
        "reason": "",
        "subtasks": [],
    }
    if not isinstance(output_text, str) or not output_text.strip():
        return result

    text = output_text.replace("\r\n", "\n").strip()

    # Optional pure-JSON signal payload support
    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            sig = str(payload.get("signal") or "").strip().upper()
            if sig in ("NEEDS_DECOMPOSITION", "BLOCKED"):
                result["signal"] = sig
                result["needs_decomposition"] = sig == "NEEDS_DECOMPOSITION"
                result["blocked"] = sig == "BLOCKED"
                result["reason"] = str(payload.get("reason") or "").strip()
                raw_subs = payload.get("subtasks")
                if isinstance(raw_subs, list):
                    result["subtasks"] = [str(s).strip() for s in raw_subs if str(s).strip()][:20]
                return result

    lines = text.splitlines()
    in_code_fence = False
    collecting_subtasks = False
    seen_subtasks = set()

    for line in lines:
        fence_match = _CODE_FENCE_RE.match(line)
        if fence_match:
            lang = fence_match.group(1).strip().lower()
            if not in_code_fence:
                if lang in _CODE_LANGS:
                    in_code_fence = True
            else:
                in_code_fence = False
            continue
        if in_code_fence:
            continue

        sig_match = _SIGNAL_LINE_RE.match(line)
        if sig_match:
            sig = sig_match.group(1).upper()
            reason = (sig_match.group(2) or "").strip()
            if not result["signal"]:
                result["signal"] = sig
            if sig == "NEEDS_DECOMPOSITION":
                result["needs_decomposition"] = True
                collecting_subtasks = True
            elif sig == "BLOCKED":
                result["blocked"] = True
                collecting_subtasks = False
            if reason and not result["reason"]:
                result["reason"] = reason
            continue

        if result["signal"] and not result["reason"]:
            reason_match = _REASON_LINE_RE.match(line)
            if reason_match:
                result["reason"] = reason_match.group(1).strip()
                continue

        if collecting_subtasks:
            stripped = line.strip()
            if not stripped:
                continue
            sub_match = _SUBTASK_LINE_RE.match(line)
            if sub_match:
                item = sub_match.group(1).strip()
                if item and item not in seen_subtasks and len(result["subtasks"]) < 20:
                    seen_subtasks.add(item)
                    result["subtasks"].append(item)
                continue
            if stripped.startswith("#") and result["subtasks"]:
                collecting_subtasks = False

    return result


def _classify_text_block(text):
    if _EMPTY_OUTPUT_RE.search(text):
        return "empty_output"
    if _MISSING_CHECK_RE.search(text):
        return "missing_check"
    if _TIMEOUT_RE.search(text):
        return "timeout"
    if _CONTEXT_OVERFLOW_RE.search(text):
        return "context_overflow"
    if _NEEDS_DECOMP_RE.search(text):
        return "needs_decomposition"
    if _SYNTAX_RE.search(text):
        return "syntax"
    if _IMPORT_RE.search(text):
        return "import_error"
    if _TYPE_ERROR_RE.search(text):
        return "type_error"
    if _ASSERTION_RE.search(text):
        return "assertion"
    if _BARE_TIMEOUT_RE.search(text):
        return "timeout"
    if _RUNTIME_RE.search(text):
        return "runtime"
    return "unknown"


def classify_error(error_text, output_text=""):
    """Classify an error into Synapse V2's deterministic Python error taxonomy."""
    err = error_text.strip() if isinstance(error_text, str) else ""
    out = output_text.strip() if isinstance(output_text, str) else ""

    if out:
        sig = parse_worker_signal(out)
        if sig["needs_decomposition"]:
            return "needs_decomposition"

    if err and re.search(r"\bNEEDS_DECOMPOSITION\b", err, re.IGNORECASE):
        return "needs_decomposition"

    if not err and not out:
        return "empty_output"

    if err:
        kind = _classify_text_block(err)
        if kind != "unknown":
            return kind

    if out:
        kind = _classify_text_block(out)
        if kind != "unknown":
            return kind

    return "unknown"


def strategy_directive(strategy, prior_attempt=None, experience_note=""):
    """Return concise Chinese execution guidance appended to task prompts per attempt."""
    if not strategy:
        strategy = "direct"
    if strategy not in _STRATEGY_DIRECTIVES:
        raise ValueError(f"无效的执行策略：{strategy}")

    parts = [_STRATEGY_DIRECTIVES[strategy]]
    prior = _as_dict(prior_attempt)
    if prior:
        attempt_no = prior.get("attempt_no") or 1
        prev_strategy = prior.get("strategy") or "direct"
        prev_err_type = prior.get("error_type") or "unknown"
        prev_summary = _truncate(prior.get("summary") or prior.get("error") or "", 220)
        stats = []
        ct = int(prior.get("checks_total") or 0)
        cp = int(prior.get("checks_passed") or 0)
        tt = int(prior.get("tests_total") or 0)
        tp = int(prior.get("tests_passed") or 0)
        if ct > 0:
            stats.append(f"检查 {cp}/{ct}")
        if tt > 0:
            stats.append(f"测试 {tp}/{tt}")
        stats_str = f"（{'，'.join(stats)}）" if stats else ""
        ref = f"上一轮参考：第 {attempt_no} 次（策略 {prev_strategy}，错误类型 {prev_err_type}{stats_str}）"
        if prev_summary:
            ref += f"：{prev_summary}"
        parts.append(ref)

    note = experience_note.strip() if isinstance(experience_note, str) else ""
    if note:
        parts.append("同项目有效经验：" + _truncate(note, 260))

    return "\n".join(parts)


def hash_output(output_text):
    """Compute stable SHA-256 prefix hash for normalized output text."""
    if not isinstance(output_text, str):
        return ""
    norm = output_text.replace("\r\n", "\n").strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def hash_error(error_text, error_type=""):
    """Compute stable SHA-256 prefix hash for normalized error text and type."""
    err = error_text.strip() if isinstance(error_text, str) else ""
    etype = error_type.strip() if isinstance(error_type, str) else ""
    if not err and not etype:
        return ""
    norm = err.replace("\r\n", "\n")
    norm = _ISO_TS_RE.sub("<TS>", norm)
    norm = _TMP_PATH_RE.sub("<TMP>", norm)
    norm = _HEX_ADDR_RE.sub("<HEX>", norm)
    norm = _DURATION_RE.sub("<DUR>", norm)
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    payload = f"{etype.lower()}:{norm}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _auto_check_counts(task_dict, output_text):
    raw_checks = task_dict.get("checks") or ""
    if not isinstance(raw_checks, str) or not raw_checks.strip():
        return 0, 0
    lines = [line.strip() for line in raw_checks.splitlines() if line.strip()]
    if not lines:
        return 0, 0
    out = output_text if isinstance(output_text, str) else ""
    passed = sum(1 for item in lines if item in out)
    return passed, len(lines)


def list_attempts(db, task_id):
    """Return ordered attempt history for a task."""
    rows = db.execute(
        "SELECT * FROM attempts WHERE task_id=? ORDER BY attempt_no ASC, id ASC",
        (int(task_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def record_attempt(
    db,
    task,
    strategy="direct",
    status=None,
    error=None,
    output=None,
    *,
    error_type=None,
    worker=None,
    model=None,
    revision=None,
    context_hash=None,
    checks_passed=None,
    checks_total=None,
    tests_passed=0,
    tests_total=0,
    ms=None,
    tokens=None,
    summary="",
    attempt_no=None,
):
    """Persist one execution attempt into `attempts` with stable error/output hashes."""
    t = _as_dict(task)
    if "id" not in t or t["id"] is None:
        raise ValueError("task 必须包含有效的 id")
    task_id = int(t["id"])
    if not strategy:
        strategy = "direct"
    if strategy not in STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")

    err_text = (t.get("error") or "") if error is None else (error or "")
    out_text = (t.get("output") or "") if output is None else (output or "")
    eff_status = (
        status
        if status is not None
        else (t.get("status") or ("failed" if err_text else "review"))
    )

    sig = parse_worker_signal(out_text)
    if error_type is None:
        if err_text or eff_status in ("failed", "error", "blocked", "escalated") or sig["needs_decomposition"]:
            eff_error_type = classify_error(err_text, out_text)
        else:
            eff_error_type = ""
    else:
        eff_error_type = error_type.strip()

    err_hash = hash_error(err_text, eff_error_type) if (err_text or eff_error_type) else ""
    out_hash = hash_output(out_text)

    if checks_passed is None and checks_total is None:
        cp, ct = _auto_check_counts(t, out_text)
    else:
        cp = max(0, int(checks_passed or 0))
        ct = max(0, int(checks_total or 0))
    tp = max(0, int(tests_passed or 0))
    tt = max(0, int(tests_total or 0))

    if attempt_no is None:
        row = db.execute(
            "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM attempts WHERE task_id=?",
            (task_id,),
        ).fetchone()
        eff_attempt_no = int(row[0])
    else:
        eff_attempt_no = int(attempt_no)

    eff_worker = (t.get("worker") or "") if worker is None else str(worker)
    eff_model = (t.get("model") or "") if model is None else str(model)
    eff_revision = (t.get("revision") or "") if revision is None else str(revision)
    eff_ctx_hash = (t.get("context_hash") or "") if context_hash is None else str(context_hash)
    eff_ms = max(0, int((t.get("ms") or 0) if ms is None else ms))
    eff_tokens = max(0, int((t.get("tokens") or 0) if tokens is None else tokens))

    eff_summary = summary.strip() if isinstance(summary, str) else ""
    if not eff_summary:
        if err_text:
            eff_summary = _truncate(err_text.splitlines()[0], 240)
        elif sig["signal"]:
            eff_summary = _truncate(f"{sig['signal']}: {sig['reason']}" if sig["reason"] else sig["signal"], 240)
        else:
            eff_summary = f"执行结束（状态：{eff_status}）"

    created = now()
    cursor = db.execute(
        """
        INSERT INTO attempts (
            task_id, attempt_no, strategy, worker, model, revision, context_hash,
            error_type, error_hash, output_hash,
            checks_passed, checks_total, tests_passed, tests_total,
            ms, tokens, status, summary, created
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            task_id, eff_attempt_no, strategy, eff_worker, eff_model, eff_revision, eff_ctx_hash,
            eff_error_type, err_hash, out_hash,
            cp, ct, tp, tt,
            eff_ms, eff_tokens, eff_status, eff_summary, created,
        ),
    )
    row = db.execute("SELECT * FROM attempts WHERE id=?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def _is_attempt_clean_pass(attempt):
    return (
        attempt.get("status") in ("passed", "review")
        and not attempt.get("error_type")
        and not attempt.get("error_hash")
    )


def _step_progress(curr, prev, prior_attempts):
    """Evaluate whether `curr` made genuine progress relative to `prior_attempts`."""
    if _is_attempt_clean_pass(curr):
        return True, "当前尝试已消除错误并进入验收/通过"

    best_tests = max((int(a.get("tests_passed") or 0) for a in prior_attempts), default=0)
    best_checks = max((int(a.get("checks_passed") or 0) for a in prior_attempts), default=0)
    curr_tests = int(curr.get("tests_passed") or 0)
    curr_checks = int(curr.get("checks_passed") or 0)

    if curr_tests > best_tests:
        return True, f"通过测试数提升（{best_tests}→{curr_tests}）"
    if curr_checks > best_checks:
        return True, f"通过检查项提升（{best_checks}→{curr_checks}）"

    prev_etype = prev.get("error_type") or ""
    curr_etype = curr.get("error_type") or ""
    if prev_etype in _EARLY_ERROR_STAGE and curr_etype in _LATER_ERROR_STAGE:
        return True, f"错误阶段推进（{prev_etype}→{curr_etype}）"

    curr_err_hash = curr.get("error_hash") or ""
    curr_out_hash = curr.get("output_hash") or ""
    seen_err_hashes = {a.get("error_hash") for a in prior_attempts if a.get("error_hash")}
    seen_out_hashes = {a.get("output_hash") for a in prior_attempts if a.get("output_hash")}

    duplicate_output = bool(curr_out_hash) and curr_out_hash in seen_out_hashes
    if (
        curr_err_hash
        and curr_err_hash not in seen_err_hashes
        and not duplicate_output
        and curr_etype not in _NON_PROGRESS_ERROR_TYPES
    ):
        return True, f"出现新错误焦点（{curr_etype or 'unknown'}），输出有实质变化"

    if duplicate_output:
        return False, "输出内容与历史尝试重复，未产生有效进展"
    if curr_err_hash and curr_err_hash in seen_err_hashes:
        return False, f"仍停留在相同错误（{curr_etype or 'unknown'}），无实质进展"
    return False, f"本轮未产生可量化进展（{curr_etype or 'unknown'}）"


def evaluate_progress(db, task_id):
    """Compare latest attempt against prior attempts and apply Loop Guard."""
    attempts = list_attempts(db, task_id)
    count = len(attempts)
    if count == 0:
        return {
            "progressed": False,
            "loop_detected": False,
            "reason": "尚无执行记录",
            "attempts_count": 0,
            "no_progress_streak": 0,
        }

    if count == 1:
        if _is_attempt_clean_pass(attempts[0]):
            return {
                "progressed": True,
                "loop_detected": False,
                "reason": "首次尝试已达成目标",
                "attempts_count": 1,
                "no_progress_streak": 0,
            }
        return {
            "progressed": False,
            "loop_detected": False,
            "reason": "首次尝试失败，已建立基线",
            "attempts_count": 1,
            "no_progress_streak": 0,
        }

    streak = 0
    last_progressed = False
    last_reason = ""
    for idx in range(1, count):
        curr = attempts[idx]
        prev = attempts[idx - 1]
        prior = attempts[:idx]
        prog, reason = _step_progress(curr, prev, prior)
        if prog:
            streak = 0
        else:
            streak += 1
        last_progressed = prog
        last_reason = reason

    latest = attempts[-1]
    prev = attempts[-2]
    prior = attempts[:-1]

    if _is_attempt_clean_pass(latest):
        return {
            "progressed": True,
            "loop_detected": False,
            "reason": last_reason,
            "attempts_count": count,
            "no_progress_streak": 0,
        }

    same_strategy_error = bool(latest.get("error_hash")) and any(
        a.get("strategy") == latest.get("strategy") and a.get("error_hash") == latest.get("error_hash")
        for a in prior
    )
    same_output_twice = (
        bool(latest.get("output_hash")) and latest.get("output_hash") == prev.get("output_hash")
    ) or (
        not latest.get("output_hash")
        and not prev.get("output_hash")
        and latest.get("error_type") == "empty_output"
        and prev.get("error_type") == "empty_output"
    )
    stalled = streak >= 2

    triggers = []
    if same_strategy_error:
        triggers.append(f"相同策略（{latest.get('strategy')}）重复触发相同错误")
    if same_output_twice:
        triggers.append("连续两次输出完全重复")
    if stalled:
        triggers.append(f"连续 {streak} 次尝试无实质进展")

    loop_detected = bool(triggers)
    final_reason = f"触发循环保护：{'；'.join(triggers)}" if loop_detected else last_reason
    return {
        "progressed": bool(last_progressed and not loop_detected),
        "loop_detected": loop_detected,
        "reason": final_reason,
        "attempts_count": count,
        "no_progress_streak": streak,
    }


def lookup_experience(db, project, kind, error_type, exclude_strategies=(), model="", revision=""):
    """Find the best proven untried strategy from `experiences` for (project, kind, error_type)."""
    proj = (project or "默认项目").strip() or "默认项目"
    k = (kind or "code").strip() or "code"
    etype = (error_type or "").strip()
    if not etype:
        return None
    excluded = set(exclude_strategies or ())
    rows = db.execute(
        """
        SELECT * FROM experiences
        WHERE project=? AND kind=? AND error_type=? AND successes > failures
        ORDER BY updated DESC, id DESC
        """,
        (proj, k, etype),
    ).fetchall()
    candidates = []
    for row in rows:
        item = dict(row)
        strat = item.get("strategy") or ""
        if strat not in STRATEGIES or strat in excluded:
            continue
        exact_model = 1 if (model and item.get("model") == model and item.get("revision") == revision) else 0
        net = int(item.get("successes") or 0) - int(item.get("failures") or 0)
        total = max(1, int(item.get("successes") or 0) + int(item.get("failures") or 0))
        rate = int(item.get("successes") or 0) / total
        candidates.append((exact_model, net, rate, item.get("updated") or "", item))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]), reverse=True)
    return candidates[0][4]


def _normalize_hint(jev_hint):
    if isinstance(jev_hint, dict):
        raw = jev_hint.get("strategy")
    else:
        raw = jev_hint
    if not isinstance(raw, str):
        return ""
    hint = raw.strip()
    return hint if hint in STRATEGIES else ""


_TEMP_TAG_RE = re.compile(r"\[temp\s*=\s*([0-9]+(?:\.[0-9]+)?)\]", re.IGNORECASE)
_BULLET_SPLIT_RE = re.compile(r"^\s*(?:\d+[.)、]\s+|[-*•]\s+)(.+)$")
_VALID_SUBTASK_KINDS = frozenset({"auto", "plan", "code", "fix", "review", "docs"})


def _has_temp_retry(attempts):
    """Detect whether a task has already tried a non-zero temperature fallback attempt."""
    for attempt in attempts or ():
        summary = str(attempt.get("summary") or "")
        match = _TEMP_TAG_RE.search(summary)
        if match:
            try:
                if float(match.group(1)) > 0:
                    return True
            except ValueError:
                return True
        if "非零温度" in summary:
            return True
        strat = str(attempt.get("strategy") or "")
        if strat.endswith(":temp") or "[temp=" in strat.lower():
            return True
    return False


def _extract_context_file_list(task_dict):
    ctx_files = _normalize_paths(task_dict.get("context_files"))
    if ctx_files:
        return ctx_files
    ctx = task_dict.get("context") or ""
    if not isinstance(ctx, str) or not ctx:
        return []
    raw_hdrs = [
        re.sub(r"\s*\((?:L\d+-L\d+|AST:[^)]+)\)\s*$", "", m.group(1).strip())
        for m in _FILE_HEADER_RE.finditer(ctx)
    ]
    return _normalize_paths(raw_hdrs)


def _partition_into_chunks(items, max_chunks=3):
    n = len(items)
    if n <= 1:
        return [list(items)] if n == 1 else []
    k = min(max_chunks, n)
    base, rem = divmod(n, k)
    chunks = []
    pos = 0
    for i in range(k):
        size = base + (1 if i < rem else 0)
        chunks.append(list(items[pos : pos + size]))
        pos += size
    return chunks


def _extract_prompt_segments(prompt_text):
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        return []
    lines = [ln.strip() for ln in prompt_text.replace("\r\n", "\n").splitlines() if ln.strip()]
    bullets = []
    for ln in lines:
        m = _BULLET_SPLIT_RE.match(ln)
        if m:
            seg = m.group(1).strip()
            if len(seg) >= 4:
                bullets.append(seg)
    if len(bullets) >= 2:
        return bullets

    clauses = []
    for ln in lines:
        for part in re.split(r"[;；]+", ln):
            seg = part.strip()
            if len(seg) >= 6:
                clauses.append(seg)
    seen = set()
    unique = []
    for c in clauses:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique if len(unique) >= 2 else []


def build_auto_subtasks(task, signal_info=None, reason=""):
    """Build atomic subtask specs directly consumable by `planner.split_task_into_subtasks`."""
    t = _as_dict(task)
    project = (t.get("project") or "默认项目").strip() or "默认项目"
    raw_prompt = (t.get("prompt") or "").strip()
    raw_title = (t.get("title") or "").strip()
    if not raw_title:
        first_line = next((ln.strip() for ln in raw_prompt.splitlines() if ln.strip()), "")
        raw_title = first_line or f"任务 #{t.get('id', '?')}"
    base_title = _truncate(raw_title, 72)
    base_prompt = raw_prompt or base_title

    kind = (t.get("kind") or "code").strip()
    if kind not in _VALID_SUBTASK_KINDS:
        kind = "code"

    read_files = _normalize_paths(t.get("read_files"))
    write_files = _normalize_paths(t.get("write_files"))
    context = str(t.get("context") or "")[:36000]
    context_files = _extract_context_file_list(t)
    target_fn = (t.get("target_function") or "").strip()
    test_command = (t.get("test_command") or "").strip()[:500]

    if signal_info is None:
        sig = parse_worker_signal(t.get("output") or "")
    elif isinstance(signal_info, dict):
        sig = signal_info
    else:
        sig = {}

    eff_reason = (reason or "").strip() or str(sig.get("reason") or "").strip()
    reason_line = f"拆分原因：{eff_reason}\n" if eff_reason else ""

    def _make_sub(idx, title, prompt, *, sub_write=None, sub_read=None, sub_kind=None,
                  sub_target="", sub_test_cmd=None):
        eff_k = sub_kind if (sub_kind in _VALID_SUBTASK_KINDS) else kind
        return {
            "ref": f"S{idx}",
            "project": project,
            "title": _truncate(title, 150),
            "prompt": _truncate(prompt, 11500),
            "kind": eff_k,
            "read_files": list(read_files) if sub_read is None else list(sub_read),
            "write_files": list(write_files) if sub_write is None else list(sub_write),
            "target_function": _truncate(sub_target, 400),
            "test_command": test_command if sub_test_cmd is None else str(sub_test_cmd or "")[:500],
            "context": context,
        }

    # 1. Prefer explicit subtasks from worker signal_info
    raw_subs = sig.get("subtasks") if isinstance(sig.get("subtasks"), list) else []
    cleaned_subs = [item for item in raw_subs if (isinstance(item, str) and item.strip()) or isinstance(item, dict)]
    if cleaned_subs:
        cleaned_subs = cleaned_subs[:8]
        out = []
        total = len(cleaned_subs)
        for idx, item in enumerate(cleaned_subs, 1):
            if isinstance(item, dict):
                sub_prompt = str(item.get("prompt") or item.get("title") or "").strip()
                if not sub_prompt:
                    continue
                sub_title = str(item.get("title") or "").strip() or f"{base_title} - 子任务 {idx}/{total}"
                sub_wf = _normalize_paths(item.get("write_files")) if "write_files" in item else list(write_files)
                sub_rf = _normalize_paths(item.get("read_files")) if "read_files" in item else list(read_files)
                sub_kind = item.get("kind") or kind
                sub_tf = str(item.get("target_function") or target_fn).strip()
                sub_tc = item.get("test_command") if "test_command" in item else test_command
                spec = _make_sub(
                    len(out) + 1,
                    sub_title,
                    sub_prompt,
                    sub_write=sub_wf,
                    sub_read=sub_rf,
                    sub_kind=sub_kind,
                    sub_target=sub_tf,
                    sub_test_cmd=sub_tc,
                )
                if isinstance(item.get("ref"), str) and item["ref"].strip():
                    spec["ref"] = item["ref"].strip()[:64]
                if isinstance(item.get("depends_on_refs"), list):
                    spec["depends_on_refs"] = list(item["depends_on_refs"])
                out.append(spec)
            else:
                text = item.strip()
                matched_wf = [wf for wf in write_files if wf in text or wf.rsplit("/", 1)[-1] in text]
                if matched_wf:
                    sub_wf = matched_wf
                elif len(write_files) == total:
                    sub_wf = [write_files[idx - 1]]
                else:
                    sub_wf = list(write_files)
                sub_prompt = (
                    f"【自动拆分 {idx}/{total}】{text}\n"
                    f"{reason_line}"
                    f"原始任务背景：{base_prompt}\n"
                    "请仅完成当前子任务范围，保证输出简洁完整且可验证。"
                )
                out.append(
                    _make_sub(
                        len(out) + 1,
                        f"{base_title} - 子任务 {idx}: {text}",
                        sub_prompt,
                        sub_write=sub_wf,
                        sub_target=target_fn,
                    )
                )
        if out:
            return out

    # 2. Split per write_file when >= 2 write_files are declared
    if len(write_files) >= 2:
        total = len(write_files)
        out = []
        for idx, wf in enumerate(write_files, 1):
            sub_prompt = (
                f"【按文件拆分 {idx}/{total}】仅针对文件 `{wf}` 完成对应改动与自检。\n"
                f"{reason_line}"
                f"原始任务目标：{base_prompt}\n"
                f"约束：本次仅允许修改 `{wf}`，严禁修改其他文件。"
            )
            out.append(
                _make_sub(
                    idx,
                    f"{base_title} - 文件 {idx}/{total}: {wf}",
                    sub_prompt,
                    sub_write=[wf],
                    sub_read=read_files,
                    sub_target=target_fn,
                    sub_test_cmd=test_command,
                )
            )
        return out

    # 3a. Split by multiple target_function symbols (2-3 subtasks)
    symbols = []
    if target_fn:
        seen_sym = set()
        for sym in re.split(r"[,;、\s]+", target_fn):
            s = sym.strip()
            if s and s not in seen_sym:
                seen_sym.add(s)
                symbols.append(s)
    if len(symbols) >= 2:
        chunks = _partition_into_chunks(symbols, max_chunks=3)
        total = len(chunks)
        out = []
        for idx, chunk in enumerate(chunks, 1):
            sym_str = ", ".join(chunk)
            sub_prompt = (
                f"【按目标符号拆分 {idx}/{total}】聚焦实现/修复符号：{sym_str}。\n"
                f"{reason_line}"
                f"原始任务目标：{base_prompt}\n"
                "请保持其余既有接口稳定，仅完成本批次符号并验证。"
            )
            out.append(
                _make_sub(
                    idx,
                    f"{base_title} - 符号组 {idx}/{total}: {sym_str}",
                    sub_prompt,
                    sub_target=sym_str,
                )
            )
        return out

    # 3b. Split by multiple context_files (2-3 subtasks)
    if len(context_files) >= 2:
        chunks = _partition_into_chunks(context_files, max_chunks=3)
        total = len(chunks)
        out = []
        for idx, chunk in enumerate(chunks, 1):
            files_str = ", ".join(chunk)
            merged_reads = sorted(set(read_files) | set(chunk))
            sub_prompt = (
                f"【按上下文模块拆分 {idx}/{total}】聚焦处理相关文件：{files_str}。\n"
                f"{reason_line}"
                f"原始任务目标：{base_prompt}\n"
                "请聚焦本批上下文涉及的接口与逻辑，控制输出篇幅。"
            )
            out.append(
                _make_sub(
                    idx,
                    f"{base_title} - 模块 {idx}/{total}: {files_str}",
                    sub_prompt,
                    sub_read=merged_reads,
                    sub_target=target_fn,
                )
            )
        return out

    # 3c. Split by multi-segment requirements in prompt (2-3 subtasks)
    segments = _extract_prompt_segments(raw_prompt)
    if len(segments) >= 2:
        chunks = _partition_into_chunks(segments, max_chunks=3)
        total = len(chunks)
        out = []
        for idx, chunk in enumerate(chunks, 1):
            seg_text = "\n".join(f"- {s}" for s in chunk)
            sub_prompt = (
                f"【按需求分段拆分 {idx}/{total}】仅完成以下子需求：\n{seg_text}\n"
                f"{reason_line}"
                f"总体背景：{base_title}\n"
                "请保持改动最小且可独立验证。"
            )
            out.append(
                _make_sub(
                    idx,
                    f"{base_title} - 阶段 {idx}/{total}: {chunk[0]}",
                    sub_prompt,
                    sub_target=target_fn,
                )
            )
        return out

    # 4. Fallback: 2-step split ("骨架与接口确认" -> "核心实现与验证")
    step1_kind = "plan" if kind in ("code", "fix", "auto") else kind
    step1_write = [] if kind in ("code", "fix", "auto") else list(write_files)
    return [
        _make_sub(
            1,
            f"{base_title} - 步骤 1：骨架与接口确认",
            (
                "【自动拆分 1/2：骨架与接口确认】\n"
                f"{reason_line}"
                "请先梳理核心数据结构、函数签名、边界条件与最小改动清单（输出精炼设计骨架，避免冗长全文）：\n"
                f"{base_prompt}"
            ),
            sub_write=step1_write,
            sub_kind=step1_kind,
            sub_target=target_fn,
            sub_test_cmd="",
        ),
        _make_sub(
            2,
            f"{base_title} - 步骤 2：核心实现与验证",
            (
                "【自动拆分 2/2：核心实现与验证】\n"
                f"{reason_line}"
                "基于上一步确认的接口骨架与边界清单，完成核心实现、异常处理与测试验证：\n"
                f"{base_prompt}"
            ),
            sub_write=write_files,
            sub_kind=kind,
            sub_target=target_fn,
            sub_test_cmd=test_command,
        ),
    ]


def choose_next_step(
    db,
    task,
    strategy_mode=DEFAULT_STRATEGY_MODE,
    jev_hint=None,
    can_decompose=True,
    allow_temp_fallback=True,
):
    """Decide whether to retry (with a changed strategy), decompose, or escalate."""
    policy = mode_policy(strategy_mode)
    t = _as_dict(task)
    if "id" not in t or t["id"] is None:
        raise ValueError("task 必须包含有效的 id")
    task_id = int(t["id"])

    attempts = list_attempts(db, task_id)
    tried = {a["strategy"] for a in attempts if a.get("strategy")}
    latest = attempts[-1] if attempts else None
    progress = evaluate_progress(db, task_id)
    max_attempts = int(policy["max_local_attempts"])

    output_text = t.get("output") or ""
    sig = parse_worker_signal(output_text)
    finish_reason = str(t.get("finish_reason") or "").strip().lower()
    if latest and latest.get("error_type"):
        latest_error_type = latest["error_type"]
    elif t.get("error") or sig["needs_decomposition"]:
        latest_error_type = classify_error(t.get("error") or "", output_text)
    else:
        latest_error_type = ""

    decompose_available = bool(can_decompose) and ("decompose" not in tried)
    temp_fallback_ready = (
        bool(allow_temp_fallback)
        and (not decompose_available)
        and (not _has_temp_retry(attempts))
        and (len(attempts) < max_attempts)
    )

    # 1. Explicit decomposition signal, context overflow, or finish_reason == "length"
    is_truncated = latest_error_type == "context_overflow" or finish_reason == "length"
    is_decomp_signal = latest_error_type == "needs_decomposition" or sig["needs_decomposition"]
    if is_truncated or is_decomp_signal:
        if decompose_available and len(attempts) < max_attempts:
            why = (
                "输出或上下文达到 token 上限（截断），优先拆分子任务打破确定性截断锁死"
                if is_truncated
                else "检测到任务拆分信号，转为拆分子任务"
            )
            return {
                "action": "decompose",
                "strategy": "decompose",
                "temperature": None,
                "reason": why,
                "directive": strategy_directive("decompose", prior_attempt=latest),
            }
        return {
            "action": "escalate",
            "strategy": latest["strategy"] if latest else "decompose",
            "temperature": None,
            "reason": "拆分后或达到尝试上限仍无法收敛，升级处理",
            "directive": "",
        }

    # 2. Local attempt budget exhaustion
    if len(attempts) >= max_attempts:
        return {
            "action": "escalate",
            "strategy": latest["strategy"] if latest else "direct",
            "temperature": None,
            "reason": f"已达 {policy['mode']} 模式本机最大尝试次数（{len(attempts)}/{max_attempts}），升级处理",
            "directive": "",
        }

    # 3. Loop Guard stall detection (with strict P2 non-zero temperature fallback ONLY when decompose is unavailable)
    if progress["loop_detected"]:
        if temp_fallback_ready:
            return {
                "action": "retry",
                "strategy": "rollback_retry",
                "temperature": 0.3,
                "reason": "拆分策略不可用，启用非零温度(0.3)换路评估",
                "directive": strategy_directive("rollback_retry", prior_attempt=latest),
            }
        return {
            "action": "escalate",
            "strategy": latest["strategy"] if latest else "direct",
            "temperature": None,
            "reason": f"{progress['reason']}，停止重复试错并升级处理",
            "directive": "",
        }

    # 4. Explicit BLOCKED signal when worker declares missing external prerequisites
    if sig["blocked"]:
        return {
            "action": "escalate",
            "strategy": latest["strategy"] if latest else "direct",
            "temperature": None,
            "reason": f"执行器报告阻塞（{sig['reason'] or '缺少必要前提条件'}），升级处理",
            "directive": "",
        }

    # 5. Proven experience from same project + kind + error_type
    if latest_error_type:
        excluded = set(tried)
        if not can_decompose:
            excluded.add("decompose")
        exp = lookup_experience(
            db,
            project=t.get("project") or "默认项目",
            kind=t.get("kind") or "code",
            error_type=latest_error_type,
            exclude_strategies=excluded,
            model=t.get("model") or "",
            revision=t.get("revision") or "",
        )
        if exp is not None:
            strat = exp["strategy"]
            action = "decompose" if strat == "decompose" else "retry"
            note = exp.get("note") or ""
            return {
                "action": action,
                "strategy": strat,
                "temperature": None,
                "reason": f"命中同项目历史经验（成功 {exp['successes']} 次），优先采用策略 {strat}",
                "directive": strategy_directive(strat, prior_attempt=latest, experience_note=note),
            }

    # 6. Respect valid untried Jev strategy hint
    hint = _normalize_hint(jev_hint)
    if hint and hint not in tried and (can_decompose or hint != "decompose"):
        action = "decompose" if hint == "decompose" else "retry"
        return {
            "action": action,
            "strategy": hint,
            "temperature": None,
            "reason": f"采纳决策建议策略 {hint}",
            "directive": strategy_directive(hint, prior_attempt=latest),
        }

    # 7. Deterministic escalation ladder
    for strat in ESCALATION_LADDER:
        if strat == "decompose" and not can_decompose:
            continue
        if strat not in tried:
            action = "decompose" if strat == "decompose" else "retry"
            if len(attempts) == 0:
                reason = f"初始执行策略 {strat}"
            else:
                reason = f"按策略阶梯切换至 {strat}（第 {len(attempts) + 1}/{max_attempts} 次）"
            return {
                "action": action,
                "strategy": strat,
                "temperature": None,
                "reason": reason,
                "directive": strategy_directive(strat, prior_attempt=latest),
            }

    # 8. Normal deterministic strategies exhausted before attempt cap
    if temp_fallback_ready:
        return {
            "action": "retry",
            "strategy": "rollback_retry",
            "temperature": 0.3,
            "reason": "拆分策略不可用，启用非零温度(0.3)换路评估",
            "directive": strategy_directive("rollback_retry", prior_attempt=latest),
        }

    return {
        "action": "escalate",
        "strategy": latest["strategy"] if latest else "decompose",
        "temperature": None,
        "reason": "所有本地策略阶梯均已尝试，升级处理",
        "directive": "",
    }


def _resolve_prior_error_type(db, task_dict):
    task_id = task_dict.get("id")
    if task_id is not None:
        row = db.execute(
            """
            SELECT error_type FROM attempts
            WHERE task_id=? AND COALESCE(error_type, '') != ''
            ORDER BY attempt_no DESC, id DESC LIMIT 1
            """,
            (int(task_id),),
        ).fetchone()
        if row and row["error_type"]:
            return row["error_type"]

    parent_id = task_dict.get("parent")
    if parent_id is not None:
        row = db.execute(
            """
            SELECT error_type FROM attempts
            WHERE task_id=? AND COALESCE(error_type, '') != ''
            ORDER BY attempt_no DESC, id DESC LIMIT 1
            """,
            (int(parent_id),),
        ).fetchone()
        if row and row["error_type"]:
            return row["error_type"]
        # Fallback to parent row in tasks table if present
        has_tasks = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        if has_tasks:
            prow = db.execute("SELECT error, output FROM tasks WHERE id=?", (int(parent_id),)).fetchone()
            if prow and (prow["error"] or ""):
                return classify_error(prow["error"], prow["output"] or "")

    if task_dict.get("error"):
        return classify_error(task_dict["error"], task_dict.get("output") or "")
    return ""


def record_experience(db, task, strategy, succeeded=True, note="", error_type=None):
    """Update `experiences` when a strategy resolves (or fails on) a previously failed task.

    Successes are only recorded for verified/approved tasks (never unverified `review` tasks).
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")
    t = _as_dict(task)

    # Guard: never promote unverified outputs into the Experience Store
    status = t.get("status")
    if succeeded and status is not None and status != "" and status != "passed":
        return None
    if t.get("lab"):
        return None

    etype = (error_type or "").strip() or _resolve_prior_error_type(db, t)
    if not etype:
        return None

    project = (t.get("project") or "默认项目").strip() or "默认项目"
    kind = (t.get("kind") or "code").strip() or "code"
    model = (t.get("model") or "").strip()
    revision = (t.get("revision") or "").strip()
    clean_note = _truncate(note.strip() if isinstance(note, str) else "", 400)
    stamp = now()

    if succeeded:
        db.execute(
            """
            INSERT INTO experiences (
                project, kind, error_type, strategy, model, revision,
                successes, failures, note, updated
            ) VALUES (?,?,?,?,?,?,1,0,?,?)
            ON CONFLICT(project, kind, error_type, strategy, model, revision) DO UPDATE SET
                successes = experiences.successes + 1,
                note = CASE WHEN excluded.note != '' THEN excluded.note ELSE experiences.note END,
                updated = excluded.updated
            """,
            (project, kind, etype, strategy, model, revision, clean_note, stamp),
        )
    else:
        db.execute(
            """
            INSERT INTO experiences (
                project, kind, error_type, strategy, model, revision,
                successes, failures, note, updated
            ) VALUES (?,?,?,?,?,?,0,1,?,?)
            ON CONFLICT(project, kind, error_type, strategy, model, revision) DO UPDATE SET
                failures = experiences.failures + 1,
                note = CASE WHEN excluded.note != '' THEN excluded.note ELSE experiences.note END,
                updated = excluded.updated
            """,
            (project, kind, etype, strategy, model, revision, clean_note, stamp),
        )

    row = db.execute(
        """
        SELECT * FROM experiences
        WHERE project=? AND kind=? AND error_type=? AND strategy=? AND model=? AND revision=?
        """,
        (project, kind, etype, strategy, model, revision),
    ).fetchone()
    return dict(row) if row else None


def _architect_questions(error_type, affected_files, target_function):
    target_hint = f"（目标符号：{target_function}）" if target_function else ""
    file_hint = f"（涉及 {', '.join(affected_files[:3])}）" if affected_files else ""
    by_type = {
        "syntax": [
            f"目标代码{file_hint}是否存在特定 Python 版本语法约束或模板格式要求？",
            "请确认期望的最小函数/类签名，避免本地模型补全时破坏既有语法结构。",
        ],
        "import_error": [
            f"涉及模块{file_hint}的导入路径、循环依赖或可选依赖边界应如何组织？",
            "缺失的符号是应从现有模块导出，还是应改为注入依赖？",
        ],
        "type_error": [
            f"目标接口{target_hint}的参数类型、空值约定与返回值结构是否有未明示的契约？",
            "应调整调用方数据格式，还是在被调函数内部增加兼容层？",
        ],
        "assertion": [
            f"失败断言{file_hint}对应的核心业务规则与边界行为应以哪一版设计为准？",
            "是否存在本地模型未掌握的隐含状态前置条件或并发顺序要求？",
        ],
        "missing_check": [
            "必需检查项是否需要放宽匹配口径，或明确具体应输出的关键标识与结构？",
            f"在满足所有检查项的前提下，{file_hint or '当前模块'}的最小实现要点是什么？",
        ],
        "context_overflow": [
            "请确认如何将该任务拆分为 2-4 个上下文独立的原子子任务及依赖顺序。",
            "每个子任务最小必需的只读文件与可写文件边界是什么？",
        ],
        "needs_decomposition": [
            "请审核并调整建议的子任务拆分方案与先后依赖顺序。",
            "各子任务的独立验收命令或断言标准分别是什么？",
        ],
        "timeout": [
            f"失败路径{file_hint}是否存在死循环、阻塞 I/O 或过高算法复杂度？",
            "是否需要提供更小的确定性复现用例或拆分耗时步骤？",
        ],
        "runtime": [
            f"运行时异常{file_hint}是否源于外部环境状态、数据不变量或边界输入处理？",
            "请指明首选的防御性处理策略（显式抛错、回退默认值还是前置校验）。",
        ],
    }
    questions = list(by_type.get(error_type, [
        f"请诊断当前持续失败的根因{file_hint}{target_hint}，并给出最小可行修改方向。",
    ]))
    questions.append("在保持既有对外接口与受保护验收测试不变的前提下，下一步应交给本地模型的精确指令是什么？")
    return questions[:4]


def _extract_code_references(task_dict, attempts, extra_refs=None):
    refs = []
    seen = set()

    def _add(item):
        clean = _truncate(str(item or "").strip(), 180)
        if clean and clean not in seen and len(refs) < 8:
            seen.add(clean)
            refs.append(clean)

    for ref in (extra_refs or ()):
        _add(ref)

    # Extract traceback file:line pointers from task error and attempts
    texts = [task_dict.get("error") or ""]
    texts.extend(a.get("summary") or "" for a in attempts)
    for text in texts:
        for match in _TB_FILE_RE.finditer(text or ""):
            fpath, lineno, fn = match.group(1), match.group(2), match.group(3)
            label = f"{fpath}:{lineno}" + (f" ({fn})" if fn else "")
            _add(label)

    # Extract compact file headers from context (never dump raw file bodies)
    ctx = task_dict.get("context") or ""
    if isinstance(ctx, str) and ctx:
        for match in _FILE_HEADER_RE.finditer(ctx):
            _add(f"上下文文件：{match.group(1).strip()}")

    target_fn = (task_dict.get("target_function") or "").strip()
    if target_fn:
        _add(f"目标符号：{target_fn}")

    for path in _normalize_paths(task_dict.get("write_files")):
        _add(f"可写文件：{path}")

    return refs


def build_escalation_report(
    task,
    attempts,
    *,
    reason="",
    error_type="",
    code_refs=None,
    questions=None,
    task_ids=None,
):
    """Build a structured, minimal-context High-End AI Help Report (dict + Markdown)."""
    t = _as_dict(task)
    project = (t.get("project") or "默认项目").strip() or "默认项目"
    raw_title = (t.get("title") or "").strip()
    if not raw_title:
        prompt_lines = [ln.strip() for ln in (t.get("prompt") or "").splitlines() if ln.strip()]
        raw_title = prompt_lines[0] if prompt_lines else f"任务 #{t.get('id', '?')}"
    title = _truncate(raw_title, 120)
    kind = (t.get("kind") or "code").strip() or "code"
    eff_error_type = (
        (error_type or "").strip()
        or (attempts[-1].get("error_type") if attempts else "")
        or classify_error(t.get("error") or "", t.get("output") or "")
    )
    eff_reason = (reason or "").strip() or f"本地尝试无法收敛（错误类型：{eff_error_type}）"

    write_files = _normalize_paths(t.get("write_files"))
    read_files = _normalize_paths(t.get("read_files"))
    target_fn = (t.get("target_function") or "").strip()
    symbols = [s.strip() for s in re.split(r"[,;\s]+", target_fn) if s.strip()] if target_fn else []
    affected_files = write_files or read_files

    eff_task_ids = sorted({int(i) for i in (task_ids or ([t["id"]] if t.get("id") is not None else []))})

    progression = []
    for a in attempts[-10:]:
        progression.append({
            "task_id": int(a.get("task_id") or t.get("id") or 0),
            "attempt_no": int(a.get("attempt_no") or 0),
            "strategy": a.get("strategy") or "direct",
            "worker": a.get("worker") or "",
            "model": a.get("model") or "",
            "error_type": a.get("error_type") or "",
            "error_hash": a.get("error_hash") or "",
            "checks": f"{int(a.get('checks_passed') or 0)}/{int(a.get('checks_total') or 0)}",
            "tests": f"{int(a.get('tests_passed') or 0)}/{int(a.get('tests_total') or 0)}",
            "status": a.get("status") or "",
            "summary": _truncate(a.get("summary") or "", 180),
        })

    minimal_refs = _extract_code_references(t, attempts, extra_refs=code_refs)
    if questions:
        concise_questions = [_truncate(str(q).strip(), 200) for q in questions if str(q).strip()][:5]
    else:
        concise_questions = _architect_questions(eff_error_type, affected_files, target_fn)

    prompt_summary = _truncate(re.sub(r"\s+", " ", t.get("prompt") or ""), 360)

    md_lines = [
        f"# 高阶 AI 协作求助单：{title}",
        "",
        "## 问题摘要",
        f"- 项目：{project}",
        f"- 任务编号：{', '.join(f'#{i}' for i in eff_task_ids) or '未指定'}",
        f"- 类型：{kind} | 错误分类：`{eff_error_type}`",
        f"- 升级原因：{eff_reason}",
    ]
    if prompt_summary:
        md_lines.append(f"- 任务目标：{prompt_summary}")

    md_lines.extend(["", "## 涉及文件与符号"])
    md_lines.append(f"- 可写文件：{', '.join(write_files) if write_files else '未限定'}")
    md_lines.append(f"- 只读文件：{', '.join(read_files) if read_files else '无'}")
    md_lines.append(f"- 目标符号：{', '.join(symbols) if symbols else '未指定'}")

    md_lines.extend(["", "## 尝试历程与错误演进"])
    if progression:
        for p in progression:
            md_lines.append(
                f"- #{p['task_id']} 第 {p['attempt_no']} 次 [{p['strategy']}] "
                f"({p['model'] or p['worker'] or 'local'}) -> `{p['error_type'] or p['status']}` "
                f"| 检查 {p['checks']} | 测试 {p['tests']} | {p['summary']}"
            )
    else:
        md_lines.append("- 暂无历史尝试记录")

    md_lines.extend(["", "## 最小代码引用"])
    if minimal_refs:
        for ref in minimal_refs:
            md_lines.append(f"- {ref}")
    else:
        md_lines.append("- 无附加代码定位引用")

    md_lines.extend(["", "## 待架构师确认的问题"])
    for idx, q in enumerate(concise_questions, 1):
        md_lines.append(f"{idx}. {q}")

    return {
        "problem": {
            "project": project,
            "task_ids": eff_task_ids,
            "title": title,
            "kind": kind,
            "error_type": eff_error_type,
            "reason": eff_reason,
            "summary": prompt_summary,
        },
        "affected": {
            "write_files": write_files,
            "read_files": read_files,
            "target_function": target_fn,
            "symbols": symbols,
        },
        "progression": progression,
        "code_references": minimal_refs,
        "questions": concise_questions,
        "markdown": "\n".join(md_lines),
    }


def _as_escalation(row):
    item = dict(row)
    item["task_ids"] = [int(x) for x in _parse_json_list(item.get("task_ids")) if isinstance(x, int) or str(x).isdigit()]
    raw_report = item.get("report") or ""
    parsed_report = None
    if isinstance(raw_report, str) and raw_report.strip().startswith("{"):
        try:
            parsed_report = json.loads(raw_report)
        except ValueError:
            parsed_report = None
    if isinstance(parsed_report, dict):
        item["report"] = parsed_report
        item["report_markdown"] = parsed_report.get("markdown", "")
    else:
        item["report"] = raw_report
        item["report_markdown"] = raw_report if isinstance(raw_report, str) else ""
    return item


def _cluster_identity(task_dict, error_type):
    project = (task_dict.get("project") or "默认项目").strip() or "默认项目"
    write_files = _normalize_paths(task_dict.get("write_files"))
    if write_files:
        scope = ",".join(write_files[:6])
    else:
        read_files = _normalize_paths(task_dict.get("read_files"))
        ctx_files = _normalize_paths(task_dict.get("context_files"))
        if not ctx_files and isinstance(task_dict.get("context"), str):
            raw_hdrs = [
                re.sub(r"\s*\((?:L\d+-L\d+|AST:[^)]+)\)\s*$", "", m.group(1).strip())
                for m in _FILE_HEADER_RE.finditer(task_dict["context"])
            ]
            ctx_files = _normalize_paths(raw_hdrs)
        target_fn = (task_dict.get("target_function") or "").strip()
        if read_files:
            scope = ",".join(read_files[:6])
        elif ctx_files:
            scope = ",".join(ctx_files[:6])
        elif target_fn:
            scope = target_fn[:120]
        else:
            scope = "general"
    cluster_key = f"{project}|{error_type}|{scope}"
    fingerprint = hashlib.sha256(cluster_key.encode("utf-8")).hexdigest()[:24]
    return project, cluster_key, fingerprint


def escalate_task(db, task, reason="", error_type="", code_refs=None, questions=None):
    """Create or deduplicate/cluster an escalation with a minimal-context High-End AI report."""
    t = _as_dict(task)
    if "id" not in t or t["id"] is None:
        raise ValueError("task 必须包含有效的 id")
    task_id = int(t["id"])

    attempts = list_attempts(db, task_id)
    eff_error_type = (
        (error_type or "").strip()
        or (attempts[-1].get("error_type") if attempts else "")
        or classify_error(t.get("error") or "", t.get("output") or "")
    )
    project, cluster_key, fingerprint = _cluster_identity(t, eff_error_type)
    stamp = now()

    existing = db.execute("SELECT * FROM escalations WHERE fingerprint=?", (fingerprint,)).fetchone()
    if existing is not None:
        existing_ids = [
            int(x)
            for x in _parse_json_list(existing["task_ids"])
            if isinstance(x, int) or str(x).isdigit()
        ]
        if task_id not in existing_ids:
            existing_ids.append(task_id)
        existing_ids = sorted(set(existing_ids))

        # Gather bounded attempt progression across all clustered tasks
        placeholders = ",".join("?" for _ in existing_ids)
        cluster_attempts = [
            dict(r)
            for r in db.execute(
                f"SELECT * FROM attempts WHERE task_id IN ({placeholders}) ORDER BY id ASC",
                tuple(existing_ids),
            ).fetchall()
        ]
        report = build_escalation_report(
            t,
            cluster_attempts or attempts,
            reason=reason,
            error_type=eff_error_type,
            code_refs=code_refs,
            questions=questions,
            task_ids=existing_ids,
        )
        title = existing["title"] or report["problem"]["title"]
        db.execute(
            """
            UPDATE escalations
            SET task_ids=?, title=?, status='open', report=?, updated=?
            WHERE id=?
            """,
            (
                json.dumps(existing_ids),
                title,
                json.dumps(report, ensure_ascii=False),
                stamp,
                existing["id"],
            ),
        )
        row = db.execute("SELECT * FROM escalations WHERE id=?", (existing["id"],)).fetchone()
        res = _as_escalation(row)
        res["deduplicated"] = True
        return res

    task_ids = [task_id]
    report = build_escalation_report(
        t,
        attempts,
        reason=reason,
        error_type=eff_error_type,
        code_refs=code_refs,
        questions=questions,
        task_ids=task_ids,
    )
    title = report["problem"]["title"]
    cursor = db.execute(
        """
        INSERT INTO escalations (
            fingerprint, project, cluster_key, task_ids, title, status, report, resolution, created, updated
        ) VALUES (?,?,?,?,?,'open',?,'',?,?)
        """,
        (
            fingerprint,
            project,
            cluster_key,
            json.dumps(task_ids),
            title,
            json.dumps(report, ensure_ascii=False),
            stamp,
            stamp,
        ),
    )
    row = db.execute("SELECT * FROM escalations WHERE id=?", (cursor.lastrowid,)).fetchone()
    res = _as_escalation(row)
    res["deduplicated"] = False
    return res


def list_escalations(db, status=None, project=None, limit=50):
    """List escalations filtered by optional status/project, open items first."""
    clauses = []
    params = []
    if status:
        clauses.append("status=?")
        params.append(status.strip())
    if project:
        clauses.append("project=?")
        params.append(project.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = max(1, min(int(limit or 50), 500))
    rows = db.execute(
        f"""
        SELECT * FROM escalations {where}
        ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, updated DESC, id DESC
        LIMIT ?
        """,
        (*params, lim),
    ).fetchall()
    return [_as_escalation(r) for r in rows]


def resolve_escalation(db, escalation_id, resolution, status="resolved"):
    """Resolve or dismiss an escalation entry with architect guidance."""
    eff_status = (status or "resolved").strip()
    if eff_status not in ESCALATION_STATUSES:
        raise ValueError(f"无效的升级状态：{status}")
    res_text = resolution.strip() if isinstance(resolution, str) else ""
    if eff_status != "open" and not res_text:
        raise ValueError("请填写处理结论或架构师指引")
    row = db.execute("SELECT * FROM escalations WHERE id=?", (int(escalation_id),)).fetchone()
    if row is None:
        raise KeyError("升级记录不存在")
    db.execute(
        "UPDATE escalations SET status=?, resolution=?, updated=? WHERE id=?",
        (eff_status, _truncate(res_text, 4000), now(), int(escalation_id)),
    )
    updated = db.execute("SELECT * FROM escalations WHERE id=?", (int(escalation_id),)).fetchone()
    return _as_escalation(updated)


def log_event(db, event_type, detail="", level="info", task_id=None, worker="", max_rows=EVENT_RETENTION):
    """Append a structured event into `events` and trim rows beyond `max_rows` (default 500)."""
    etype = event_type.strip() if isinstance(event_type, str) else ""
    if not etype:
        raise ValueError("event_type 不能为空")
    lvl = (level or "info").strip().lower()
    if lvl == "warning":
        lvl = "warn"
    if lvl not in EVENT_LEVELS:
        raise ValueError(f"无效的事件级别：{level}")
    if isinstance(detail, (dict, list)):
        detail_text = json.dumps(detail, ensure_ascii=False)
    else:
        detail_text = str(detail or "")
    detail_text = _truncate(detail_text, 2000)
    tid = int(task_id) if task_id is not None else None
    w = str(worker or "").strip()
    ts = now()

    cursor = db.execute(
        "INSERT INTO events (ts, level, event_type, task_id, worker, detail) VALUES (?,?,?,?,?,?)",
        (ts, lvl, etype, tid, w, detail_text),
    )
    if max_rows and int(max_rows) > 0:
        cutoff = db.execute(
            "SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?",
            (int(max_rows),),
        ).fetchone()
        if cutoff is not None:
            db.execute("DELETE FROM events WHERE id <= ?", (cutoff[0],))

    row = db.execute("SELECT * FROM events WHERE id=?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def recent_events(db, limit=50, task_id=None, level=None, event_type=None):
    """Return newest structured events matching optional filters."""
    clauses = []
    params = []
    if task_id is not None:
        clauses.append("task_id=?")
        params.append(int(task_id))
    if level:
        lvl = level.strip().lower()
        if lvl == "warning":
            lvl = "warn"
        clauses.append("level=?")
        params.append(lvl)
    if event_type:
        clauses.append("event_type=?")
        params.append(event_type.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = max(1, min(int(limit or 50), EVENT_RETENTION))
    rows = db.execute(
        f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?",
        (*params, lim),
    ).fetchall()
    return [dict(r) for r in rows]


def snapshot(db, strategy_mode=DEFAULT_STRATEGY_MODE):
    """Return lightweight solver metrics summary for Engine.state() and Dashboard."""
    policy = mode_policy(strategy_mode)
    open_esc = db.execute("SELECT count(*) FROM escalations WHERE status='open'").fetchone()[0]
    total_attempts = db.execute("SELECT count(*) FROM attempts").fetchone()[0]
    exp_count = db.execute("SELECT count(*) FROM experiences WHERE successes > failures").fetchone()[0]
    ev_count = db.execute("SELECT count(*) FROM events").fetchone()[0]
    return {
        "strategy_mode": policy["mode"],
        "policy": policy,
        "open_escalations": int(open_esc),
        "total_attempts": int(total_attempts),
        "experiences_count": int(exp_count),
        "events_count": int(ev_count),
    }
