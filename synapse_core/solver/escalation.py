"""Escalation clustering, minimal-context architect reports, and resolution persistence."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from synapse_core.common import FILE_HEADER_RE, parse_json_list, truncate_text, utc_now
from synapse_core.solver.errors import classify_error, normalize_paths
from synapse_core.solver.store import ESCALATION_STATUSES, list_attempts
from synapse_core.solver.strategies import as_dict

_TB_FILE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+([\w.<>]+))?')


def _architect_questions(error_type: str, affected_files: list[str], target_function: str) -> list[str]:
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
    questions = list(
        by_type.get(error_type, [f"请诊断当前持续失败的根因{file_hint}{target_hint}，并给出最小可行修改方向。"])
    )
    questions.append("在保持既有对外接口与受保护验收测试不变的前提下，下一步应交给本地模型的精确指令是什么？")
    return questions[:4]


def _extract_code_references(
    task_dict: dict[str, Any],
    attempts: list[dict[str, Any]],
    extra_refs: Any = None,
) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()

    def _add(item: Any) -> None:
        clean = truncate_text(str(item or "").strip(), 180)
        if clean and clean not in seen and len(refs) < 8:
            seen.add(clean)
            refs.append(clean)

    for ref in extra_refs or ():
        _add(ref)

    texts = [task_dict.get("error") or ""] + [a.get("summary") or "" for a in attempts]
    for text in texts:
        for match in _TB_FILE_RE.finditer(text or ""):
            fpath, lineno, fn = match.group(1), match.group(2), match.group(3)
            _add(f"{fpath}:{lineno}" + (f" ({fn})" if fn else ""))

    ctx = task_dict.get("context") or ""
    if isinstance(ctx, str) and ctx:
        for match in FILE_HEADER_RE.finditer(ctx):
            _add(f"上下文文件：{match.group(1).strip()}")

    target_fn = (task_dict.get("target_function") or "").strip()
    if target_fn:
        _add(f"目标符号：{target_fn}")

    for path in normalize_paths(task_dict.get("write_files")):
        _add(f"可写文件：{path}")
    return refs


def _format_escalation_markdown(
    *,
    title: str,
    project: str,
    eff_task_ids: list[int],
    kind: str,
    eff_error_type: str,
    eff_reason: str,
    prompt_summary: str,
    write_files: list[str],
    read_files: list[str],
    symbols: list[str],
    progression: list[dict[str, Any]],
    minimal_refs: list[str],
    questions: list[str],
) -> str:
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
    md_lines.extend([f"- {ref}" for ref in minimal_refs] or ["- 无附加代码定位引用"])

    md_lines.extend(["", "## 待架构师确认的问题"])
    for idx, q in enumerate(questions, 1):
        md_lines.append(f"{idx}. {q}")
    return "\n".join(md_lines)


def build_escalation_report(
    task: Any,
    attempts: list[dict[str, Any]],
    *,
    reason: str = "",
    error_type: str = "",
    code_refs: Any = None,
    questions: Any = None,
    task_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build a structured, minimal-context High-End AI Help Report (dict + Markdown)."""
    t = as_dict(task)
    project = (t.get("project") or "默认项目").strip() or "默认项目"
    raw_title = (t.get("title") or "").strip()
    if not raw_title:
        prompt_lines = [ln.strip() for ln in (t.get("prompt") or "").splitlines() if ln.strip()]
        raw_title = prompt_lines[0] if prompt_lines else f"任务 #{t.get('id', '?')}"
    title = truncate_text(raw_title, 120)
    kind = (t.get("kind") or "code").strip() or "code"
    eff_error_type = (
        (error_type or "").strip()
        or (attempts[-1].get("error_type") if attempts else "")
        or classify_error(t.get("error") or "", t.get("output") or "")
    )
    eff_reason = (reason or "").strip() or f"本地尝试无法收敛（错误类型：{eff_error_type}）"

    write_files = normalize_paths(t.get("write_files"))
    read_files = normalize_paths(t.get("read_files"))
    target_fn = (t.get("target_function") or "").strip()
    symbols = [s.strip() for s in re.split(r"[,;\s]+", target_fn) if s.strip()] if target_fn else []
    affected_files = write_files or read_files
    eff_task_ids = sorted({int(i) for i in (task_ids or ([t["id"]] if t.get("id") is not None else []))})

    progression = [
        {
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
            "summary": truncate_text(a.get("summary") or "", 180),
        }
        for a in attempts[-10:]
    ]

    minimal_refs = _extract_code_references(t, attempts, extra_refs=code_refs)
    concise_questions = (
        [truncate_text(str(q).strip(), 200) for q in questions if str(q).strip()][:5]
        if questions
        else _architect_questions(eff_error_type, affected_files, target_fn)
    )
    prompt_summary = truncate_text(re.sub(r"\s+", " ", t.get("prompt") or ""), 360)

    markdown = _format_escalation_markdown(
        title=title,
        project=project,
        eff_task_ids=eff_task_ids,
        kind=kind,
        eff_error_type=eff_error_type,
        eff_reason=eff_reason,
        prompt_summary=prompt_summary,
        write_files=write_files,
        read_files=read_files,
        symbols=symbols,
        progression=progression,
        minimal_refs=minimal_refs,
        questions=concise_questions,
    )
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
        "markdown": markdown,
    }


def _as_escalation(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["task_ids"] = [int(x) for x in parse_json_list(item.get("task_ids")) if isinstance(x, int) or str(x).isdigit()]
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


def _cluster_identity(task_dict: dict[str, Any], error_type: str) -> tuple[str, str, str]:
    project = (task_dict.get("project") or "默认项目").strip() or "默认项目"
    write_files = normalize_paths(task_dict.get("write_files"))
    if write_files:
        scope = ",".join(write_files[:6])
    else:
        read_files = normalize_paths(task_dict.get("read_files"))
        ctx_files = normalize_paths(task_dict.get("context_files"))
        if not ctx_files and isinstance(task_dict.get("context"), str):
            raw_hdrs = [
                re.sub(r"\s*\((?:L\d+-L\d+|AST:[^)]+)\)\s*$", "", m.group(1).strip())
                for m in FILE_HEADER_RE.finditer(task_dict["context"])
            ]
            ctx_files = normalize_paths(raw_hdrs)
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


def escalate_task(
    db: sqlite3.Connection,
    task: Any,
    reason: str = "",
    error_type: str = "",
    code_refs: Any = None,
    questions: Any = None,
) -> dict[str, Any]:
    """Create or deduplicate/cluster an escalation with a minimal-context High-End AI report."""
    t = as_dict(task)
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
    stamp = utc_now()

    existing = db.execute("SELECT * FROM escalations WHERE fingerprint=?", (fingerprint,)).fetchone()
    if existing is not None:
        existing_ids = sorted(
            {int(x) for x in parse_json_list(existing["task_ids"]) if isinstance(x, int) or str(x).isdigit()} | {task_id}
        )
        placeholders = ",".join("?" for _ in existing_ids)
        cluster_attempts = [
            dict(r)
            for r in db.execute(
                f"SELECT * FROM attempts WHERE task_id IN ({placeholders}) ORDER BY id ASC",
                tuple(existing_ids),
            ).fetchall()
        ]
        report = build_escalation_report(
            t, cluster_attempts or attempts, reason=reason, error_type=eff_error_type,
            code_refs=code_refs, questions=questions, task_ids=existing_ids,
        )
        title = existing["title"] or report["problem"]["title"]
        db.execute(
            "UPDATE escalations SET task_ids=?, title=?, status='open', report=?, updated=? WHERE id=?",
            (json.dumps(existing_ids), title, json.dumps(report, ensure_ascii=False), stamp, existing["id"]),
        )
        row = db.execute("SELECT * FROM escalations WHERE id=?", (existing["id"],)).fetchone()
        res = _as_escalation(row)
        res["deduplicated"] = True
        return res

    task_ids = [task_id]
    report = build_escalation_report(
        t, attempts, reason=reason, error_type=eff_error_type,
        code_refs=code_refs, questions=questions, task_ids=task_ids,
    )
    cursor = db.execute(
        """
        INSERT INTO escalations (
            fingerprint, project, cluster_key, task_ids, title, status, report, resolution, created, updated
        ) VALUES (?,?,?,?,?,'open',?,'',?,?)
        """,
        (fingerprint, project, cluster_key, json.dumps(task_ids), report["problem"]["title"],
         json.dumps(report, ensure_ascii=False), stamp, stamp),
    )
    row = db.execute("SELECT * FROM escalations WHERE id=?", (cursor.lastrowid,)).fetchone()
    res = _as_escalation(row)
    res["deduplicated"] = False
    return res


def list_escalations(
    db: sqlite3.Connection,
    status: str | None = None,
    project: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List escalations filtered by optional status/project, open items first."""
    clauses = []
    params: list[Any] = []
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


def resolve_escalation(
    db: sqlite3.Connection,
    escalation_id: int,
    resolution: str,
    status: str = "resolved",
) -> dict[str, Any]:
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
        (eff_status, truncate_text(res_text, 4000), utc_now(), int(escalation_id)),
    )
    updated = db.execute("SELECT * FROM escalations WHERE id=?", (int(escalation_id),)).fetchone()
    return _as_escalation(updated)
