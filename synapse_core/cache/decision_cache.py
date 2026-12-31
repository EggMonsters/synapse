"""Exact and risk-guarded similarity cache for task classification decisions."""

from __future__ import annotations

import sqlite3
from typing import Any

from synapse_core.common import extract_context_files
from synapse_core.context.memory import tokenize_text
from synapse_core.scheduling.rules import rule_kind

HIGH_RISK_WORDS: tuple[str, ...] = (
    "架构", "重构", "迁移", "跨模块", "安全", "权限", "加密", "数据库", "事务", "并发",
    "schema", "migration", "refactor", "architecture", "security", "auth", "crypto", "concurrency",
)


def scope_profile(prompt: str, context: str = "") -> dict[str, Any]:
    """Classify task risk/scope so decision cache never reuses low-risk labels for high-risk tasks."""
    text = f"{prompt or ''}\n{context or ''}"
    lower = text[:4000].lower()
    files = extract_context_files(context) or extract_context_files(prompt)
    high_risk = (
        len(files) >= 3
        or len(prompt or "") > 2000
        or any(word in lower for word in HIGH_RISK_WORDS)
    )
    return {
        "risk": "high" if high_risk else "low",
        "files": files,
    }


def lookup_decision_cache(db: sqlite3.Connection, task: dict[str, Any]) -> tuple[str, str] | None:
    """Look up verified exact match first, then risk-guarded Dice similarity match."""
    if task["mode"] == "rules" or task["project"] == "默认项目":
        return None
    ctx_hash = task.get("context_hash") or ""
    row = db.execute(
        """SELECT id,kind FROM tasks WHERE status='passed' AND lab=0
        AND project=? AND prompt=? AND checks=? AND COALESCE(context_hash,'')=?
        AND parent IS ? AND revision=? AND model=? ORDER BY id DESC LIMIT 1""",
        (
            task["project"],
            task["prompt"],
            task["checks"],
            ctx_hash,
            task["parent"],
            task["revision"],
            task["model"],
        ),
    ).fetchone()
    if row:
        return row["kind"], f"已验收分类缓存 #{row['id']}"

    if task.get("parent") is not None:
        return None
    query_tokens = tokenize_text(task.get("title") or "", task.get("prompt") or "")
    if len(query_tokens) < 4:
        return None
    query_prompt = task.get("prompt") or ""
    query_scope = scope_profile(query_prompt, task.get("context") or "")
    if query_scope["risk"] != "low":
        return None
    query_intent = rule_kind(f"{task.get('title') or ''} {query_prompt}")
    candidates = db.execute(
        """SELECT id,title,prompt,context,kind FROM tasks
        WHERE status='passed' AND lab=0 AND project=? AND revision=? AND model=?
        ORDER BY id DESC LIMIT 40""",
        (task["project"], task["revision"], task["model"]),
    ).fetchall()
    best: tuple[float, int, str] | None = None
    for cand in candidates:
        if cand["id"] == task.get("id"):
            continue
        cand_prompt = cand["prompt"] or ""
        cand_scope = scope_profile(cand_prompt, cand["context"] or "")
        if cand_scope["risk"] != query_scope["risk"]:
            continue
        cand_intent = rule_kind(f"{cand['title'] or ''} {cand_prompt}")
        if query_intent != cand_intent or (query_intent != "code" and cand["kind"] != query_intent):
            continue
        cand_tokens = tokenize_text(cand["title"] or "", cand_prompt)
        if not cand_tokens:
            continue
        overlap = len(query_tokens & cand_tokens)
        if overlap < 4:
            continue
        dice = (2 * overlap) / (len(query_tokens) + len(cand_tokens))
        if dice >= 0.70 and (best is None or dice > best[0]):
            best = (dice, cand["id"], cand["kind"])
    if best:
        sim, source_id, kind = best
        return kind, f"相似任务决策缓存 #{source_id} ({sim:.0%})"
    return None
