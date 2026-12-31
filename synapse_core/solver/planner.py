"""Lightweight Planning Protocol, Validator, Rolling Horizon Buffer & Plan Version Manager."""

from __future__ import annotations

import fnmatch
import heapq
import json
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any

import synapse_core.context.budget as budget_mod
from synapse_core.common import (
    clean_path_list as _clean_path_list,
    cursor_dicts as _fetchall_dicts,
    cursor_one_dict as _fetchone_dict,
    parse_json_list as _parse_json_list,
    table_columns as _table_columns,
    table_exists as _table_exists,
    utc_now as now,
)

PLAN_LEVELS = ("L0", "L1", "L2", "L3")
VALID_KINDS = ("auto", "plan", "code", "fix", "review", "docs")
VALID_EFFORTS = ("auto", "default", "none", "low", "medium", "high")
VALID_RISKS = ("low", "medium", "high", "critical")
VALID_PLAN_STATUSES = ("active", "superseded", "completed", "archived", "paused")
VALID_REQUEST_STATUSES = ("open", "closed", "fulfilled", "cancelled")

_RISK_MAP_META_KEYS = frozenset({"notes", "summary", "description", "version", "owner"})
_RISK_MAP_LIST_KEYS = frozenset({
    "protected_paths", "protected", "high_risk", "critical", "locked_paths", "paths",
})
_NON_PROTECTED_VALUES = frozenset({"low", "none", "ignore", "safe", ""})


def init(db: Any) -> None:
    """Initialize lightweight planning tables and indexes (idempotent)."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY,
            project TEXT,
            version TEXT,
            level TEXT,
            title TEXT,
            architecture TEXT,
            risk_map TEXT,
            status TEXT DEFAULT 'active',
            total_tasks INTEGER DEFAULT 0,
            created TEXT,
            updated TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS plan_requests (
            id INTEGER PRIMARY KEY,
            project TEXT,
            reason TEXT,
            buffer_ready INTEGER,
            buffer_target INTEGER,
            payload TEXT,
            status TEXT DEFAULT 'open',
            created TEXT,
            updated TEXT
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_plans_project_status ON plans(project, status)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_plan_requests_project_status ON plan_requests(project, status)")


def _parse_json_maybe(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return ""
    if text[0] in ("{", "["):
        try:
            return json.loads(text)
        except ValueError:
            return value
    return value


def _serialize_text_field(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).strip()


def _truncate(text: Any, limit: int) -> str:
    if not text:
        return ""
    if not isinstance(text, str):
        text = _serialize_text_field(text)
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _normalize_path(raw: str) -> str:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _clean_int_deps(raw: Any, name: str = "depends_on", limit: int = 30) -> list[int]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{name} 必须是正整数列表") from exc
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError(f"{name} 必须是最多 {limit} 项的正整数列表")
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if type(item) is not int or item <= 0:
            raise ValueError(f"{name} 中的任务编号必须是正整数")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _clean_checks(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, list):
        lines = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("checks 列表项必须是文本")
            s = item.strip()
            if s:
                lines.append(s)
        text = "\n".join(lines)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise ValueError("checks 必须是文本或文本列表")
    if len(text) > 1500:
        raise ValueError("checks 长度不能超过 1500")
    return text


def _extract_protected_rules(risk_map: Any) -> list[tuple[str, str]]:
    """Extract normalized ``(pattern, note)`` tuples from flexible ``risk_map`` inputs."""
    if not risk_map:
        return []
    data = risk_map
    if isinstance(data, str):
        stripped = data.strip()
        if not stripped:
            return []
        try:
            data = json.loads(stripped)
        except ValueError:
            lines = [s.strip() for s in stripped.splitlines() if s.strip()]
            return [(_normalize_path(line), "protected") for line in lines if _normalize_path(line)]

    rules: list[tuple[str, str]] = []

    def _add(pattern: Any, note: str = "") -> None:
        if not isinstance(pattern, str):
            return
        norm = _normalize_path(pattern)
        if norm:
            rules.append((norm, str(note or "protected").strip()))

    def _consume_dict(obj: dict[str, Any], default_note: str) -> None:
        for key, val in obj.items():
            if not isinstance(key, str):
                continue
            if isinstance(val, bool):
                if val:
                    _add(key, default_note)
            elif isinstance(val, str):
                if val.strip().lower() not in _NON_PROTECTED_VALUES:
                    _add(key, val.strip())
            elif isinstance(val, dict):
                if val.get("protected") is False:
                    continue
                level = str(val.get("risk") or val.get("level") or default_note).strip()
                if level.lower() in _NON_PROTECTED_VALUES:
                    continue
                _add(key, str(val.get("reason") or val.get("note") or level).strip())

    def _consume_collection(obj: Any, default_note: str = "protected") -> None:
        if isinstance(obj, str):
            _add(obj, default_note)
        elif isinstance(obj, list):
            for entry in obj:
                if isinstance(entry, str):
                    _add(entry, default_note)
                elif isinstance(entry, dict):
                    pat = entry.get("path") or entry.get("pattern") or entry.get("glob") or ""
                    level = str(entry.get("risk") or entry.get("level") or default_note).strip()
                    if level.lower() not in _NON_PROTECTED_VALUES:
                        _add(pat, str(entry.get("reason") or entry.get("note") or level).strip())
        elif isinstance(obj, dict):
            _consume_dict(obj, default_note)

    if isinstance(data, list):
        _consume_collection(data)
    elif isinstance(data, dict):
        for key, val in data.items():
            if not isinstance(key, str):
                continue
            key_lower = key.strip().lower()
            if key_lower in _RISK_MAP_META_KEYS:
                continue
            if key_lower in _RISK_MAP_LIST_KEYS:
                _consume_collection(val, default_note=key_lower)
            else:
                _consume_collection({key: val}, default_note="protected")

    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for pat, note in rules:
        if pat not in seen:
            seen.add(pat)
            unique.append((pat, note))
    return unique


def _path_matches_pattern(path: str, pattern: str) -> bool:
    norm_path = _normalize_path(path)
    norm_pat = _normalize_path(pattern)
    if not norm_path or not norm_pat:
        return False
    if norm_path == norm_pat or fnmatch.fnmatchcase(norm_path, norm_pat):
        return True
    if norm_pat.endswith("/") and norm_path.startswith(norm_pat):
        return True
    if norm_path.startswith(norm_pat.rstrip("/") + "/"):
        return True
    if "/" not in norm_pat and any(ch in norm_pat for ch in "*?["):
        if fnmatch.fnmatchcase(PurePosixPath(norm_path).name, norm_pat):
            return True
    return False


def _find_cycle_sample(nodes: list[str], deps_map: dict[str, list[str]]) -> list[str]:
    node_set = set(nodes)
    state: dict[str, int] = {}
    stack: list[str] = []
    index_in_stack: dict[str, int] = {}

    for start in nodes:
        if state.get(start, 0) != 0:
            continue
        dfs = [(start, 0)]
        while dfs:
            cur, idx = dfs[-1]
            if idx == 0:
                state[cur] = 1
                index_in_stack[cur] = len(stack)
                stack.append(cur)
            neighbors = [d for d in deps_map.get(cur, ()) if d in node_set]
            if idx < len(neighbors):
                dfs[-1] = (cur, idx + 1)
                nxt = neighbors[idx]
                st = state.get(nxt, 0)
                if st == 1:
                    return stack[index_in_stack[nxt] :] + [nxt]
                if st == 0:
                    dfs.append((nxt, 0))
            else:
                dfs.pop()
                stack.pop()
                index_in_stack.pop(cur, None)
                state[cur] = 2
    return list(nodes)


def _compute_ancestors(order: list[str], deps_map: dict[str, list[str]]) -> dict[str, set[str]]:
    ancestors: dict[str, set[str]] = {}
    for ref in order:
        anc: set[str] = set()
        for dep in deps_map.get(ref, ()):
            anc.add(dep)
            anc.update(ancestors.get(dep, ()))
        ancestors[ref] = anc
    return ancestors


def _validate_required_str(obj: dict[str, Any], key: str, max_len: int, errors: list[str], label: str = "") -> str:
    prefix = f"{label} " if label else ""
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        errors.append(f"{prefix}缺少必填字段 {key}" + ("（非空字符串）" if not label else ""))
        return ""
    clean = val.strip()
    if len(clean) > max_len:
        errors.append(f"{prefix}的 {key} 长度不能超过 {max_len}" if label else f"{key} 长度不能超过 {max_len}")
    return clean


def _validate_optional_str(
    obj: dict[str, Any],
    key: str,
    max_len: int,
    errors: list[str],
    label: str,
    *,
    strip: bool = True,
) -> str:
    val = obj.get(key, "")
    if val is None:
        return ""
    if not isinstance(val, str):
        errors.append(f"{label} 的 {key} 必须是长度不超过 {max_len} 的文本")
        return ""
    clean = val.strip() if strip else val
    if len(clean) > max_len:
        errors.append(f"{label} 的 {key} 必须是长度不超过 {max_len} 的文本")
        return ""
    return clean


def _validate_blueprint_header(blueprint: dict[str, Any], errors: list[str]) -> tuple[str, str, str, str]:
    project_clean = _validate_required_str(blueprint, "project", 120, errors)
    version_clean = _validate_required_str(blueprint, "version", 64, errors)
    level = blueprint.get("level")
    if not isinstance(level, str) or level.strip() not in PLAN_LEVELS:
        errors.append(f"level 必须是 {'/'.join(PLAN_LEVELS)} 之一")
        level_clean = ""
    else:
        level_clean = level.strip()
    title_clean = _validate_required_str(blueprint, "title", 160, errors)
    return project_clean, version_clean, level_clean, title_clean


def _validate_task_spec(
    idx: int,
    raw: Any,
    ref_to_index: dict[str, int],
    errors: list[str],
) -> tuple[dict[str, Any] | None, list[str]]:
    label = f"tasks[{idx}]"
    if not isinstance(raw, dict):
        errors.append(f"{label} 必须是字典对象")
        return None, []

    ref_val = raw.get("ref")
    if not isinstance(ref_val, str) or not ref_val.strip():
        errors.append(f"{label} 缺少必填字段 ref（非空字符串）")
        ref = ""
    elif len(ref_val.strip()) > 64:
        errors.append(f"{label} 的 ref 长度不能超过 64")
        ref = ref_val.strip()
    else:
        ref = ref_val.strip()
        label = f"任务 {ref}"

    if ref:
        if ref in ref_to_index:
            errors.append(f"存在重复的任务 ref：{ref}")
        else:
            ref_to_index[ref] = idx

    t_title_clean = _validate_required_str(raw, "title", 160, errors, label)
    prompt_clean = _validate_required_str(raw, "prompt", 12000, errors, label)

    raw_kind = raw.get("kind")
    if raw_kind is None:
        kind_clean = "auto"
    elif isinstance(raw_kind, str) and raw_kind.strip() in VALID_KINDS:
        kind_clean = raw_kind.strip()
    else:
        errors.append(f"{label} 的 kind 无效：{raw_kind!r}（允许 {'/'.join(VALID_KINDS)}）")
        kind_clean = "auto"

    raw_effort = raw.get("effort")
    if raw_effort is None:
        effort_clean = "auto"
    elif isinstance(raw_effort, str) and raw_effort.strip() in VALID_EFFORTS:
        effort_clean = raw_effort.strip()
    else:
        errors.append(f"{label} 的 effort 无效：{raw_effort!r}（允许 {'/'.join(VALID_EFFORTS)}）")
        effort_clean = "auto"

    raw_priority = raw.get("priority", 0)
    if raw_priority is None:
        priority_clean = 0
    elif type(raw_priority) is int and -5 <= raw_priority <= 10:
        priority_clean = raw_priority
    else:
        errors.append(f"{label} 的 priority 必须是 -5 至 10 的整数")
        priority_clean = 0

    try:
        read_files = _clean_path_list(raw.get("read_files"), f"{label}.read_files")
    except ValueError as exc:
        errors.append(str(exc))
        read_files = []

    try:
        write_files = _clean_path_list(raw.get("write_files"), f"{label}.write_files")
    except ValueError as exc:
        errors.append(str(exc))
        write_files = []

    target_fn_clean = _validate_optional_str(raw, "target_function", 400, errors, label)
    try:
        checks_clean = _clean_checks(raw.get("checks"))
    except ValueError as exc:
        errors.append(f"{label} 的 {exc}")
        checks_clean = ""
    test_cmd_clean = _validate_optional_str(raw, "test_command", 500, errors, label)
    context_clean = _validate_optional_str(raw, "context", 36000, errors, label, strip=False)
    pref_worker_clean = _validate_optional_str(raw, "preferred_worker", 64, errors, label)

    risk_val = raw.get("risk")
    if risk_val is None or risk_val == "":
        risk_clean = ""
    elif isinstance(risk_val, str) and risk_val.strip().lower() in VALID_RISKS:
        risk_clean = risk_val.strip().lower()
    else:
        errors.append(f"{label} 的 risk 无效：{risk_val!r}（允许 {'/'.join(VALID_RISKS)}）")
        risk_clean = ""

    try:
        ext_deps = _clean_int_deps(raw.get("depends_on"), f"{label}.depends_on")
    except ValueError as exc:
        errors.append(str(exc))
        ext_deps = []

    dep_refs: list[str] = []
    dep_refs_raw = raw.get("depends_on_refs")
    if dep_refs_raw is not None:
        if not isinstance(dep_refs_raw, list) or len(dep_refs_raw) > 30:
            errors.append(f"{label} 的 depends_on_refs 必须是最多 30 项的 ref 列表")
        else:
            seen_dep: set[str] = set()
            for d in dep_refs_raw:
                if not isinstance(d, str) or not d.strip():
                    errors.append(f"{label} 的 depends_on_refs 包含无效引用：{d!r}")
                    continue
                d_clean = d.strip()
                if d_clean not in seen_dep:
                    seen_dep.add(d_clean)
                    dep_refs.append(d_clean)

    if not ref:
        return None, dep_refs
    spec = {
        "ref": ref,
        "index": idx,
        "title": t_title_clean,
        "prompt": prompt_clean,
        "kind": kind_clean,
        "effort": effort_clean,
        "priority": priority_clean,
        "read_files": read_files,
        "write_files": write_files,
        "target_function": target_fn_clean,
        "checks": checks_clean,
        "test_command": test_cmd_clean,
        "context": context_clean,
        "preferred_worker": pref_worker_clean,
        "no_cache": bool(raw.get("no_cache", False)),
        "risk": risk_clean,
        "depends_on": ext_deps,
        "depends_on_refs": dep_refs,
    }
    return spec, dep_refs


def _toposort_blueprint_tasks(
    normalized_tasks: list[dict[str, Any]],
    ref_to_task: dict[str, dict[str, Any]],
    raw_dep_refs: dict[str, list[str]],
    errors: list[str],
) -> tuple[list[str], dict[str, list[str]], bool]:
    valid_deps_map: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = defaultdict(list)
    in_degree: dict[str, int] = {}

    for spec in normalized_tasks:
        ref = spec["ref"]
        clean_refs = []
        for dep in raw_dep_refs.get(ref, ()):
            if dep == ref:
                errors.append(f"任务 {ref} 不能依赖自身")
            elif dep not in ref_to_task:
                errors.append(f"任务 {ref} 依赖了未知的任务 ref：{dep}")
            else:
                clean_refs.append(dep)
                dependents[dep].append(ref)
        valid_deps_map[ref] = clean_refs
        in_degree[ref] = len(clean_refs)

    heap: list[tuple[int, str]] = [
        (spec["index"], spec["ref"]) for spec in normalized_tasks if in_degree[spec["ref"]] == 0
    ]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        _, current = heapq.heappop(heap)
        order.append(current)
        for nxt in dependents.get(current, ()):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(heap, (ref_to_task[nxt]["index"], nxt))

    has_cycle = len(order) < len(normalized_tasks)
    if has_cycle:
        remaining = [spec["ref"] for spec in normalized_tasks if in_degree[spec["ref"]] > 0]
        cycle_path = _find_cycle_sample(remaining, valid_deps_map)
        errors.append(f"任务依赖存在循环（DAG 环检测失败）：{' -> '.join(cycle_path)}")
    return order, valid_deps_map, has_cycle


def _collect_conflict_and_budget_warnings(
    normalized_tasks: list[dict[str, Any]],
    order: list[str],
    valid_deps_map: dict[str, list[str]],
    has_cycle: bool,
    risk_map: Any,
    cwd: Any,
    max_tokens: int,
    warnings: list[str],
) -> None:
    ancestors = _compute_ancestors(order, valid_deps_map) if not has_cycle else {}

    def _is_ordered(ref_a: str, ref_b: str) -> bool:
        return (not has_cycle) and (ref_a in ancestors.get(ref_b, ()) or ref_b in ancestors.get(ref_a, ()))

    writers_by_path: dict[str, list[str]] = defaultdict(list)
    readers_by_path: dict[str, list[str]] = defaultdict(list)
    for spec in normalized_tasks:
        for path in spec["write_files"]:
            writers_by_path[path].append(spec["ref"])
        for path in spec["read_files"]:
            readers_by_path[path].append(spec["ref"])

    for path in sorted(writers_by_path):
        writers = writers_by_path[path]
        for i in range(len(writers)):
            for j in range(i + 1, len(writers)):
                if not _is_ordered(writers[i], writers[j]):
                    warnings.append(f"写冲突风险：任务 {writers[i]} 与 {writers[j]} 同时写入 {path} 且无依赖先后关系")
        for w_ref in writers:
            for r_ref in readers_by_path.get(path, ()):
                if w_ref != r_ref and not _is_ordered(w_ref, r_ref):
                    warnings.append(f"读写冲突风险：任务 {r_ref} 读取 {path}，与并发写入任务 {w_ref} 缺少依赖关系")

    protected_rules = _extract_protected_rules(risk_map)
    if protected_rules:
        for spec in normalized_tasks:
            for path in spec["write_files"]:
                for pattern, note in protected_rules:
                    if _path_matches_pattern(path, pattern):
                        warnings.append(
                            f"受保护路径告警：任务 {spec['ref']} 写入受 risk_map 保护的路径 {path}"
                            f"（规则：{pattern}，说明：{note}）"
                        )
                        break

    for spec in normalized_tasks:
        budget = budget_mod.estimate_output_tokens(spec, max_tokens=max_tokens, base_dir=cwd)
        if budget.get("warn"):
            split_cnt = len(budget.get("suggested_splits") or ())
            split_hint = f"（建议拆分为 {split_cnt} 个子任务）" if split_cnt else ""
            warnings.append(
                f"输出 Token 预算告警：任务 {spec['ref']} 预计输出约 {budget['estimated_output_tokens']} tokens"
                f"（占上限 {budget['max_tokens']} 的 {budget['ratio']:.0%}）{split_hint}"
            )


def _run_blueprint_preflight(
    normalized_tasks: list[dict[str, Any]],
    cwd: Any,
    errors: list[str],
    warnings: list[str],
) -> None:
    if cwd is None:
        return
    try:
        import synapse_core.verification.gates as gates_mod
        preflight_fn = getattr(gates_mod, "preflight_test_command", None)
    except Exception:
        try:
            import quality_gates
            preflight_fn = getattr(quality_gates, "preflight_test_command", None)
        except Exception:
            preflight_fn = None
    if not callable(preflight_fn):
        return
    for spec in normalized_tasks:
        test_cmd = spec["test_command"]
        if not test_cmd:
            continue
        try:
            pf = preflight_fn(cwd, test_cmd)
        except Exception as exc:
            warnings.append(f"测试命令预检异常：任务 {spec['ref']}（{test_cmd}）：{exc}")
            continue
        if isinstance(pf, dict) and not pf.get("ok", True):
            detail = (
                pf.get("reason")
                or pf.get("error")
                or pf.get("summary")
                or ("；".join(str(e) for e in (pf.get("errors") or ())[:3]))
                or "测试命令预检未通过"
            )
            suggestions = pf.get("suggestions") or ()
            sugg_note = f"（建议：{suggestions[0]}）" if suggestions else ""
            msg = f"测试命令预检失败：任务 {spec['ref']}（{test_cmd}）：{detail}{sugg_note}"
            if pf.get("fatal") or pf.get("severity") == "error":
                errors.append(msg)
            else:
                warnings.append(msg)
        elif pf is False:
            warnings.append(f"测试命令预检失败：任务 {spec['ref']}（{test_cmd}）")


def _validate_and_normalize_blueprint(blueprint: Any, cwd: Any = None, max_tokens: int = 4096):
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(blueprint, dict):
        return {"ok": False, "errors": ["规划蓝图必须是字典对象"], "warnings": [], "order": []}, None

    project_clean, version_clean, level_clean, title_clean = _validate_blueprint_header(blueprint, errors)
    raw_tasks = blueprint.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        errors.append("tasks 必须是非空任务列表")
        return {"ok": False, "errors": errors, "warnings": warnings, "order": []}, None

    normalized_tasks: list[dict[str, Any]] = []
    ref_to_index: dict[str, int] = {}
    ref_to_task: dict[str, dict[str, Any]] = {}
    raw_dep_refs: dict[str, list[str]] = {}
    for idx, raw in enumerate(raw_tasks):
        spec, dep_refs = _validate_task_spec(idx, raw, ref_to_index, errors)
        if spec and spec["ref"] not in ref_to_task:
            normalized_tasks.append(spec)
            ref_to_task[spec["ref"]] = spec
            raw_dep_refs[spec["ref"]] = dep_refs

    order, valid_deps_map, has_cycle = _toposort_blueprint_tasks(normalized_tasks, ref_to_task, raw_dep_refs, errors)
    _collect_conflict_and_budget_warnings(
        normalized_tasks, order, valid_deps_map, has_cycle, blueprint.get("risk_map"), cwd, max_tokens, warnings
    )
    _run_blueprint_preflight(normalized_tasks, cwd, errors, warnings)

    ok = len(errors) == 0
    result = {"ok": ok, "errors": errors, "warnings": warnings, "order": order if ok else []}
    normalized = (
        {
            "project": project_clean,
            "version": version_clean,
            "level": level_clean,
            "title": title_clean,
            "architecture": _serialize_text_field(blueprint.get("architecture")),
            "risk_map": _serialize_text_field(blueprint.get("risk_map")),
            "tasks_by_ref": ref_to_task,
            "order": order,
        }
        if ok
        else None
    )
    return result, normalized


def validate_blueprint(blueprint: Any, cwd: Any = None, max_tokens: int = 4096) -> dict[str, Any]:
    """Validate an engineering blueprint dict and return ``{ok, errors, warnings, order}``."""
    result, _ = _validate_and_normalize_blueprint(blueprint, cwd=cwd, max_tokens=max_tokens)
    return result


def _extract_inserted_id(created: Any) -> int:
    if isinstance(created, dict) and "id" in created:
        return int(created["id"])
    if type(created) is int:
        return created
    raise ValueError("insert_fn 必须返回包含整数 id 的任务字典或任务编号")


def _as_plan(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["total_tasks"] = int(item.get("total_tasks") or 0)
    item["architecture_parsed"] = _parse_json_maybe(item.get("architecture") or "")
    item["risk_map_parsed"] = _parse_json_maybe(item.get("risk_map") or "")
    return item


def _as_plan_request(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["buffer_ready"] = int(item.get("buffer_ready") or 0)
    item["buffer_target"] = int(item.get("buffer_target") or 0)
    raw_payload = item.get("payload") or ""
    parsed = _parse_json_maybe(raw_payload)
    item["payload_raw"] = raw_payload
    item["payload"] = parsed if isinstance(parsed, dict) else {}
    return item


def import_blueprint(
    db: Any,
    insert_fn: Any,
    blueprint: Any,
    supersede_previous: bool = True,
    close_open_requests: bool = False,
    cwd: Any = None,
    max_tokens: int = 4096,
) -> dict[str, Any]:
    """Validate and atomically import a blueprint and its DAG tasks into SQLite."""
    validation, normalized = _validate_and_normalize_blueprint(blueprint, cwd=cwd, max_tokens=max_tokens)
    if not validation["ok"]:
        raise ValueError("规划蓝图校验失败：" + "；".join(validation["errors"]))

    if not _table_exists(db, "plans"):
        init(db)

    stamp = now()
    project = normalized["project"]
    version = normalized["version"]
    level = normalized["level"]
    order = normalized["order"]
    tasks_by_ref = normalized["tasks_by_ref"]

    savepoint = "synapse_import_blueprint"
    db.execute(f"SAVEPOINT {savepoint}")
    try:
        if supersede_previous:
            db.execute(
                "UPDATE plans SET status='superseded', updated=? WHERE project=? AND level=? AND status='active'",
                (stamp, project, level),
            )
        cursor = db.execute(
            """INSERT INTO plans (project, version, level, title, architecture, risk_map,
                                  status, total_tasks, created, updated)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
            (project, version, level, normalized["title"], normalized["architecture"], normalized["risk_map"], len(order), stamp, stamp),
        )
        plan_id = int(cursor.lastrowid)
        ref_to_id: dict[str, int] = {}
        created_ids: list[int] = []

        for ref in order:
            spec = tasks_by_ref[ref]
            resolved_deps: list[int] = []
            seen_deps: set[int] = set()
            for dep_id in spec["depends_on"]:
                if dep_id not in seen_deps:
                    seen_deps.add(dep_id)
                    resolved_deps.append(dep_id)
            for dep_ref in spec["depends_on_refs"]:
                dep_id = ref_to_id[dep_ref]
                if dep_id not in seen_deps:
                    seen_deps.add(dep_id)
                    resolved_deps.append(dep_id)

            task_dict = {
                "project": project,
                "title": spec["title"],
                "prompt": spec["prompt"],
                "kind": spec["kind"],
                "effort": spec["effort"],
                "priority": spec["priority"],
                "read_files": list(spec["read_files"]),
                "write_files": list(spec["write_files"]),
                "target_function": spec["target_function"],
                "checks": spec["checks"],
                "test_command": spec["test_command"],
                "depends_on": resolved_deps,
                "context": spec["context"],
            }
            if spec["preferred_worker"]:
                task_dict["preferred_worker"] = spec["preferred_worker"]
            if spec["no_cache"]:
                task_dict["no_cache"] = True

            task_id = _extract_inserted_id(insert_fn(db, task_dict))
            ref_to_id[ref] = task_id
            created_ids.append(task_id)

        if close_open_requests and _table_exists(db, "plan_requests"):
            db.execute(
                "UPDATE plan_requests SET status='fulfilled', updated=? WHERE project=? AND status='open'",
                (stamp, project),
            )
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise

    return {
        "plan_id": plan_id,
        "project": project,
        "version": version,
        "level": level,
        "created_ids": created_ids,
        "ref_to_id": ref_to_id,
        "warnings": validation["warnings"],
    }


def split_task_into_subtasks(
    db: Any,
    insert_fn: Any,
    parent_task: Any,
    subtasks: list[dict[str, Any]],
    sequential: bool | None = None,
) -> dict[str, Any]:
    """Validate and insert atomic child tasks decomposed from a parent task."""
    if isinstance(parent_task, int):
        if not _table_exists(db, "tasks"):
            raise KeyError("父任务不存在")
        row = _fetchone_dict(db.execute("SELECT * FROM tasks WHERE id=?", (parent_task,)))
        if row is None:
            raise KeyError("父任务不存在")
        parent_info = row
    elif isinstance(parent_task, dict):
        parent_info = dict(parent_task)
    else:
        raise ValueError("parent_task 必须是任务字典或任务编号")

    parent_id = parent_info.get("id")
    if parent_id is not None and (type(parent_id) is not int or parent_id <= 0):
        raise ValueError("parent_task.id 必须是正整数")
    if not isinstance(subtasks, list) or not subtasks:
        raise ValueError("subtasks 必须是非空子任务列表")

    project = (parent_info.get("project") or "默认项目").strip() or "默认项目"
    parent_kind = parent_info.get("kind") if parent_info.get("kind") in VALID_KINDS else "auto"
    parent_effort = parent_info.get("effort") if parent_info.get("effort") in VALID_EFFORTS else "auto"
    parent_priority = parent_info.get("priority", 0)
    if type(parent_priority) is not int or not -5 <= parent_priority <= 10:
        parent_priority = 0
    parent_context = parent_info.get("context") or ""
    parent_upstream_deps = _clean_int_deps(parent_info.get("depends_on"), "parent.depends_on")

    has_explicit_deps = any(isinstance(s, dict) and "depends_on_refs" in s for s in subtasks)
    use_sequential = (not has_explicit_deps) if sequential is None else bool(sequential)

    used_refs = {
        raw["ref"].strip()
        for raw in subtasks
        if isinstance(raw, dict) and isinstance(raw.get("ref"), str) and raw["ref"].strip()
    }
    prepared_tasks = []
    for idx, raw in enumerate(subtasks):
        if not isinstance(raw, dict):
            raise ValueError(f"subtasks[{idx}] 必须是字典对象")
        ref = raw.get("ref")
        if ref is None:
            candidate = f"S{idx + 1}"
            suffix = 1
            while candidate in used_refs:
                suffix += 1
                candidate = f"S{idx + 1}_{suffix}"
            ref = candidate
            used_refs.add(ref)
        prompt = raw.get("prompt")
        title = raw.get("title")
        if (title is None or (isinstance(title, str) and not title.strip())) and isinstance(prompt, str) and prompt.strip():
            title = prompt.strip().splitlines()[0][:60]
        spec = dict(raw)
        spec["ref"] = ref
        spec["title"] = title
        spec.setdefault("kind", parent_kind)
        spec.setdefault("effort", parent_effort)
        spec.setdefault("priority", parent_priority)
        if "context" not in spec and parent_context:
            spec["context"] = parent_context
        prepared_tasks.append(spec)

    if use_sequential:
        prev_ref = None
        for spec in prepared_tasks:
            if "depends_on_refs" not in spec:
                spec["depends_on_refs"] = [prev_ref] if prev_ref else []
            prev_ref = spec["ref"].strip() if isinstance(spec["ref"], str) else None

    synthetic_blueprint = {
        "project": project,
        "version": f"split-{parent_id or 'root'}",
        "level": "L3",
        "title": f"子任务拆分 #{parent_id}" if parent_id else "子任务拆分",
        "tasks": prepared_tasks,
    }
    validation, normalized = _validate_and_normalize_blueprint(synthetic_blueprint)
    if not validation["ok"]:
        raise ValueError("子任务拆分校验失败：" + "；".join(validation["errors"]))

    tasks_table_exists = _table_exists(db, "tasks")
    parent_row = _fetchone_dict(db.execute("SELECT * FROM tasks WHERE id=?", (parent_id,))) if (tasks_table_exists and parent_id is not None) else None
    parent_status = (parent_row or parent_info).get("status")
    parent_output = ((parent_row or parent_info).get("output") or "").strip()
    pass_parent_in_insert = (
        parent_id is not None
        and parent_status in ("review", "passed", "failed")
        and bool(parent_output)
        and (parent_row is not None or not tasks_table_exists)
    )

    order = normalized["order"]
    tasks_by_ref = normalized["tasks_by_ref"]
    ref_to_id: dict[str, int] = {}
    child_ids: list[int] = []

    savepoint = "synapse_split_subtasks"
    db.execute(f"SAVEPOINT {savepoint}")
    try:
        for ref in order:
            spec = tasks_by_ref[ref]
            resolved_deps: list[int] = []
            seen_deps: set[int] = set()
            if not spec["depends_on_refs"] and not spec["depends_on"]:
                for up_id in parent_upstream_deps:
                    if up_id != parent_id and up_id not in seen_deps:
                        seen_deps.add(up_id)
                        resolved_deps.append(up_id)
            for dep_id in spec["depends_on"]:
                if dep_id not in seen_deps:
                    seen_deps.add(dep_id)
                    resolved_deps.append(dep_id)
            for dep_ref in spec["depends_on_refs"]:
                dep_id = ref_to_id[dep_ref]
                if dep_id not in seen_deps:
                    seen_deps.add(dep_id)
                    resolved_deps.append(dep_id)

            task_dict = {
                "project": project,
                "title": spec["title"],
                "prompt": spec["prompt"],
                "kind": spec["kind"],
                "effort": spec["effort"],
                "priority": spec["priority"],
                "read_files": list(spec["read_files"]),
                "write_files": list(spec["write_files"]),
                "target_function": spec["target_function"],
                "checks": spec["checks"],
                "test_command": spec["test_command"],
                "depends_on": resolved_deps,
                "context": spec["context"],
            }
            if spec["preferred_worker"]:
                task_dict["preferred_worker"] = spec["preferred_worker"]
            if spec["no_cache"]:
                task_dict["no_cache"] = True
            if pass_parent_in_insert:
                task_dict["parent"] = parent_id

            child_id = _extract_inserted_id(insert_fn(db, task_dict))
            if (
                parent_id is not None
                and not pass_parent_in_insert
                and tasks_table_exists
                and parent_row is not None
                and "parent" in _table_columns(db, "tasks")
            ):
                db.execute("UPDATE tasks SET parent=? WHERE id=? AND parent IS NULL", (parent_id, child_id))
            ref_to_id[ref] = child_id
            child_ids.append(child_id)
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise

    return {"parent_id": parent_id, "child_ids": child_ids, "ref_to_id": ref_to_id, "warnings": validation["warnings"]}


def buffer_status(db: Any, project: str | None = None, target: int = 10, low_watermark: int = 3) -> dict[str, Any]:
    """Inspect planning buffer health (ready vs dependency-blocked queued tasks)."""
    target = max(0, int(target))
    low_watermark = max(0, int(low_watermark))
    project_filter = project.strip() if isinstance(project, str) and project.strip() else None

    counts = {k: 0 for k in ("running", "review", "passed", "failed", "cancelled", "paused", "escalated")}
    ready_ids: list[int] = []
    blocked_ids: list[int] = []
    total_tasks = 0

    if _table_exists(db, "tasks"):
        cols = _table_columns(db, "tasks")
        has_lab, has_deps, has_project = "lab" in cols, "depends_on" in cols, "project" in cols
        select_cols = ["id", "status"]
        if has_deps:
            select_cols.append("depends_on")
        if has_project:
            select_cols.append("project")
        if has_lab:
            select_cols.append("lab")

        all_rows = _fetchall_dicts(db.execute(f"SELECT {', '.join(select_cols)} FROM tasks"))
        status_by_id = {int(r["id"]): (r.get("status") or "") for r in all_rows}
        for row in all_rows:
            if has_lab and int(row.get("lab") or 0):
                continue
            if project_filter is not None and has_project and (row.get("project") or "") != project_filter:
                continue
            total_tasks += 1
            st = (row.get("status") or "").strip()
            if st == "queued":
                deps = _parse_json_list(row.get("depends_on")) if has_deps else []
                if not deps or all(status_by_id.get(dep_id) == "passed" for dep_id in deps):
                    ready_ids.append(int(row["id"]))
                else:
                    blocked_ids.append(int(row["id"]))
            elif st in counts:
                counts[st] += 1

    ready_count = len(ready_ids)
    blocked_count = len(blocked_ids)
    open_requests = 0
    if _table_exists(db, "plan_requests"):
        if project_filter is not None:
            row = db.execute("SELECT count(*) FROM plan_requests WHERE status='open' AND project=?", (project_filter,)).fetchone()
        else:
            row = db.execute("SELECT count(*) FROM plan_requests WHERE status='open'").fetchone()
        open_requests = int(row[0] if row else 0)

    return {
        "project": project_filter,
        "target": target,
        "low_watermark": low_watermark,
        "ready_count": ready_count,
        "blocked_count": blocked_count,
        "queued_count": ready_count + blocked_count,
        "running_count": counts["running"],
        "review_count": counts["review"],
        "passed_count": counts["passed"],
        "failed_count": counts["failed"],
        "cancelled_count": counts["cancelled"],
        "paused_count": counts["paused"],
        "escalated_count": counts["escalated"],
        "escalated_or_paused_count": counts["escalated"] + counts["paused"],
        "total_tasks": total_tasks,
        "needs_replenish": ready_count < low_watermark,
        "shortfall": max(0, target - ready_count),
        "open_requests": open_requests,
        "ready_ids": ready_ids,
        "blocked_ids": blocked_ids,
    }


def get_plan(db: Any, plan_id: int) -> dict[str, Any]:
    if not _table_exists(db, "plans"):
        raise KeyError("规划不存在")
    row = _fetchone_dict(db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)))
    if row is None:
        raise KeyError("规划不存在")
    return _as_plan(row)


def list_plans(db: Any, project: str | None = None, status: str | None = None, level: str | None = None) -> list[dict[str, Any]]:
    if not _table_exists(db, "plans"):
        return []
    clauses, params = [], []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if status is not None and status != "all":
        clauses.append("status=?")
        params.append(status)
    if level is not None:
        clauses.append("level=?")
        params.append(level)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return [_as_plan(r) for r in _fetchall_dicts(db.execute(f"SELECT * FROM plans{where} ORDER BY id DESC", tuple(params)))]


def get_active_plan(db: Any, project: str, level: str | None = None) -> dict[str, Any] | None:
    plans = list_plans(db, project=project, status="active", level=level)
    return plans[0] if plans else None


def update_plan_status(db: Any, plan_id: int, status: str) -> dict[str, Any]:
    if status not in VALID_PLAN_STATUSES:
        raise ValueError(f"无效的规划状态：{status!r}（允许 {'/'.join(VALID_PLAN_STATUSES)}）")
    if not _table_exists(db, "plans"):
        raise KeyError("规划不存在")
    if not db.execute("UPDATE plans SET status=?, updated=? WHERE id=?", (status, now(), plan_id)).rowcount:
        raise KeyError("规划不存在")
    return get_plan(db, plan_id)


def _build_rolling_horizon_payload(db: Any, project: str, status: dict[str, Any]) -> dict[str, Any]:
    arch_plan = get_active_plan(db, project, level="L0") or get_active_plan(db, project)
    latest_plan = get_active_plan(db, project)
    completed_summary, failed_summary, active_tasks = [], [], []

    if _table_exists(db, "tasks"):
        cols = _table_columns(db, "tasks")
        lab_clause = " AND COALESCE(lab, 0)=0" if "lab" in cols else ""
        wf_expr = "write_files" if "write_files" in cols else "'[]' AS write_files"
        dep_expr = "depends_on" if "depends_on" in cols else "'[]' AS depends_on"
        err_expr = "error" if "error" in cols else "'' AS error"
        ev_expr = "evidence" if "evidence" in cols else "'' AS evidence"
        kind_expr = "kind" if "kind" in cols else "'auto' AS kind"

        for r in _fetchall_dicts(
            db.execute(
                f"SELECT id, title, {kind_expr}, {wf_expr} FROM tasks WHERE project=? AND status='passed'{lab_clause} ORDER BY id DESC LIMIT 15",
                (project,),
            )
        ):
            completed_summary.append({
                "id": int(r["id"]),
                "title": _truncate(r.get("title") or "", 120),
                "kind": r.get("kind") or "auto",
                "write_files": _parse_json_list(r.get("write_files")),
            })
        for r in _fetchall_dicts(
            db.execute(
                f"SELECT id, title, {kind_expr}, status, {err_expr}, {ev_expr} FROM tasks WHERE project=? AND status IN ('failed', 'escalated', 'paused'){lab_clause} ORDER BY id DESC LIMIT 10",
                (project,),
            )
        ):
            failed_summary.append({
                "id": int(r["id"]),
                "title": _truncate(r.get("title") or "", 120),
                "kind": r.get("kind") or "auto",
                "status": r.get("status") or "",
                "error": _truncate(r.get("error") or r.get("evidence") or "", 240),
            })
        for r in _fetchall_dicts(
            db.execute(
                f"SELECT id, title, status, {wf_expr}, {dep_expr} FROM tasks WHERE project=? AND status IN ('queued', 'running', 'review'){lab_clause} ORDER BY id ASC LIMIT 25",
                (project,),
            )
        ):
            active_tasks.append({
                "id": int(r["id"]),
                "title": _truncate(r.get("title") or "", 120),
                "status": r.get("status") or "",
                "write_files": _parse_json_list(r.get("write_files")),
                "depends_on": _parse_json_list(r.get("depends_on")),
            })

    return {
        "protocol": "synapse.plan_request.v2",
        "project": project,
        "architecture_version": arch_plan["version"] if arch_plan else None,
        "architecture_level": arch_plan["level"] if arch_plan else None,
        "architecture_title": arch_plan["title"] if arch_plan else "",
        "architecture_summary": _truncate(arch_plan["architecture"] if arch_plan else "", 1200),
        "latest_plan_version": latest_plan["version"] if latest_plan else None,
        "risk_map": arch_plan["risk_map_parsed"] if arch_plan else "",
        "shortfall": status["shortfall"],
        "recommended_batch_size": status["shortfall"],
        "buffer": {
            "ready": status["ready_count"],
            "blocked": status["blocked_count"],
            "running": status["running_count"],
            "review": status["review_count"],
            "target": status["target"],
            "low_watermark": status["low_watermark"],
            "shortfall": status["shortfall"],
        },
        "counts": {
            "passed": status["passed_count"],
            "failed": status["failed_count"],
            "paused": status["paused_count"],
            "escalated": status["escalated_count"],
        },
        "completed_summary": completed_summary,
        "failed_summary": failed_summary,
        "active_tasks": active_tasks,
    }


def ensure_planning_request(db: Any, project: str, target: int = 10, low_watermark: int = 3, reason: str | None = None) -> dict[str, Any] | None:
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project 必须是非空字符串")
    project_clean = project.strip()
    if not _table_exists(db, "plan_requests"):
        init(db)

    status = buffer_status(db, project=project_clean, target=target, low_watermark=low_watermark)
    if not status["needs_replenish"]:
        return None

    existing = _fetchone_dict(
        db.execute("SELECT * FROM plan_requests WHERE project=? AND status='open' ORDER BY id DESC LIMIT 1", (project_clean,))
    )
    if existing is not None:
        item = _as_plan_request(existing)
        item["created_new"] = False
        return item

    payload = _build_rolling_horizon_payload(db, project_clean, status)
    req_reason = (
        reason.strip()
        if isinstance(reason, str) and reason.strip()
        else f"规划缓冲区低于水位线（就绪 {status['ready_count']} < 阈值 {status['low_watermark']}，需补充 {status['shortfall']} 项任务）"
    )
    stamp = now()
    cursor = db.execute(
        """INSERT INTO plan_requests (project, reason, buffer_ready, buffer_target,
                                      payload, status, created, updated)
           VALUES (?, ?, ?, ?, ?, 'open', ?, ?)""",
        (project_clean, req_reason, status["ready_count"], status["target"], json.dumps(payload, ensure_ascii=False), stamp, stamp),
    )
    item = _as_plan_request(_fetchone_dict(db.execute("SELECT * FROM plan_requests WHERE id=?", (cursor.lastrowid,))))
    item["created_new"] = True
    return item


def list_plan_requests(db: Any, status: str | None = "open", project: str | None = None) -> list[dict[str, Any]]:
    if not _table_exists(db, "plan_requests"):
        return []
    clauses, params = [], []
    if status is not None and status != "all" and status != "":
        clauses.append("status=?")
        params.append(status)
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return [_as_plan_request(r) for r in _fetchall_dicts(db.execute(f"SELECT * FROM plan_requests{where} ORDER BY id DESC", tuple(params)))]


def close_plan_request(db: Any, req_id: int, status: str = "closed") -> dict[str, Any]:
    if status not in ("closed", "fulfilled", "cancelled"):
        raise ValueError(f"无效的关闭状态：{status!r}")
    if not _table_exists(db, "plan_requests"):
        raise KeyError("规划请求不存在")
    if not db.execute("UPDATE plan_requests SET status=?, updated=? WHERE id=?", (status, now(), req_id)).rowcount:
        raise KeyError("规划请求不存在")
    return _as_plan_request(_fetchone_dict(db.execute("SELECT * FROM plan_requests WHERE id=?", (req_id,))))
