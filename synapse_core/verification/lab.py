"""Small reproducible probes. Compare values and syntax without running model code."""

from __future__ import annotations

import ast
import json
from typing import Any

CASES: dict[str, tuple[str, str]] = {
    "plan": (
        "规划数据库迁移顺序",
        "安排迁移任务。A 切换读取依赖 C 和 D，B 新建列没有依赖，C 回填依赖 E，"
        "D 校验依赖 C，E 开启双写依赖 B，F 删除旧列依赖 A。只返回任务编号组成的 JSON 字符串数组。",
    ),
    "code": (
        "生成分页偏移表达式",
        "给定从 1 开始的正整数页码 page 和每页数量 size。求从 0 开始的首条记录偏移。"
        "只返回一个 Python 表达式，不加代码围栏。先对 page 做减法再乘 size。",
    ),
    "fix": (
        "修复可变默认参数",
        "Python 函数 def collect(item, bucket=[]): 每次执行 bucket.append(item) 后返回 bucket。"
        "要让未传参时每次新建列表，同时允许传入空列表并原地修改它。"
        "只返回 JSON，default 为新的 Python 默认值的源码字符串，condition 为创建新列表的 if 判断表达式源码字符串，不含 if 和冒号。",
    ),
    "review": (
        "定位边界条件缺陷",
        "代码审查：调用方要求 index 为负或越界时返回 None，否则返回对应元素。"
        "1 def get(xs, index):\n2     if index < 0 or index > len(xs):\n"
        "3         return None\n4     return xs[index]\n"
        "只返回 JSON，line 为需要修改的行号，index 为当 xs=[4,5,6] 时触发异常的最小非负整数。",
    ),
    "docs": (
        "提取接口契约",
        "为接口整理文档。POST /jobs 接收必需的字符串 name、可选的 integer priority 和必需的字符串 repo。"
        "成功返回 202，冲突返回 409。只返回 JSON 对象，键为 method、path、required（按字母排序的必填字段名数组）、success（数字）。",
    ),
}

EXPECTED: dict[str, Any] = {
    "plan": ["B", "E", "C", "D", "A", "F"],
    "fix": {"default": "None", "condition": "bucket is None"},
    "review": {"line": 2, "index": 3},
    "docs": {"method": "POST", "path": "/jobs", "required": ["name", "repo"], "success": 202},
}


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 中有重复字段")
    return result


def grade(kind: str, output: str) -> str:
    """Grade one built-in benchmark probe output deterministically."""
    try:
        if kind == "code":
            tree = ast.dump(ast.parse(output, mode="eval"))
            if any(
                tree == ast.dump(ast.parse(expr, mode="eval"))
                for expr in ("(page - 1) * size", "size * (page - 1)")
            ):
                return ""
            return "表达式结构与要求不一致"
        actual = json.loads(output, object_pairs_hook=unique_object)
        if json.dumps(actual, sort_keys=True) == json.dumps(EXPECTED[kind], sort_keys=True):
            return ""
        return "与预期不符：" + json.dumps(EXPECTED[kind], ensure_ascii=False)
    except (ValueError, SyntaxError, RecursionError, TypeError):
        return "格式有误，请对照题目检查结果"
