"""Engineering Health & Technical Debt Analyzer for Synapse V2.1 (Section 06).

Pure Python 3.12 stdlib static analyzer designed to prevent quality degradation
during long autonomous runs:
- Per-function McCabe cyclomatic complexity, line lengths, top-level imports,
  and normalized AST-body SHA-256 hashes (for duplicate function detection).
- Project-wide scanning with directory exclusions, high-complexity/long-function
  reporting, duplicate function clustering, exact DFS/Johnson circular import
  detection across local modules, structured Technical Debt Queue items, and
  honest raw metrics (never fake composite scores).
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tokenize
from typing import Any, Iterable

DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset({
    ".venv",
    "venv",
    "__pycache__",
    ".synapse",
    ".git",
    ".hg",
    ".svn",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
    "build",
    "dist",
})

DEFAULT_COMPLEXITY_THRESHOLD = 12
DEFAULT_BLOCKING_COMPLEXITY_THRESHOLD = 25
DEFAULT_LINE_THRESHOLD = 100
DEFAULT_BLOCKING_LINE_THRESHOLD = 200
DEFAULT_MIN_DUPLICATE_NODES = 10
DEFAULT_MAX_CYCLES = 100

_CATEGORY_ORDER = {
    "syntax_error": 0,
    "circular_import": 1,
    "high_complexity": 2,
    "long_function": 3,
    "duplicate_function": 4,
}


def _normalize_display_path(raw: str) -> str:
    text = raw.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_docstring_stmt(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
    ):
        return True
    return False


def _decode_python_bytes(raw_bytes: bytes) -> tuple[str | None, str | None]:
    if b"\x00" in raw_bytes:
        return None, "Null byte encountered in Python source file"
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        try:
            return raw_bytes.decode("utf-8-sig"), None
        except UnicodeDecodeError as exc:
            return None, f"UTF-8 decode error: {exc}"
    try:
        return raw_bytes.decode("utf-8"), None
    except UnicodeDecodeError:
        pass
    try:
        encoding, _ = tokenize.detect_encoding(iter(raw_bytes.splitlines(keepends=True)).__next__)
        return raw_bytes.decode(encoding), None
    except (SyntaxError, LookupError, UnicodeDecodeError) as exc:
        return None, f"Encoding decode error: {exc}"


def _extract_param_names(args: ast.arguments) -> list[str]:
    names: list[str] = []
    for arg in args.posonlyargs:
        names.append(arg.arg)
    for arg in args.args:
        names.append(arg.arg)
    if args.vararg is not None:
        names.append(args.vararg.arg)
    for arg in args.kwonlyargs:
        names.append(arg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


def _collect_scope_locals(stmts: list[ast.stmt], param_names: list[str]) -> dict[str, str]:
    """Build deterministic alpha-renaming map for parameters and locally bound names."""
    external_names: set[str] = set()
    imported_names: set[str] = set()
    bound_order: list[str] = []
    bound_seen: set[str] = set()

    def _record_bound(name: str | None) -> None:
        if name and name not in bound_seen:
            bound_seen.add(name)
            bound_order.append(name)

    def _walk_scope(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _record_bound(node.name)
            return
        if isinstance(node, ast.ClassDef):
            _record_bound(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            external_names.update(node.names)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name.split(".", 1)[0]
                imported_names.add(bound)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            _record_bound(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            _record_bound(node.name)
        elif isinstance(node, ast.MatchAs) and node.name:
            _record_bound(node.name)
        elif isinstance(node, ast.MatchStar) and node.name:
            _record_bound(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            _record_bound(node.rest)

        for child in ast.iter_child_nodes(node):
            _walk_scope(child)

    for stmt in stmts:
        _walk_scope(stmt)

    name_map: dict[str, str] = {}
    for idx, pname in enumerate(param_names):
        name_map[pname] = f"$p{idx}"

    local_idx = 0
    for bname in bound_order:
        if bname in name_map or bname in external_names or bname in imported_names:
            continue
        name_map[bname] = f"$v{local_idx}"
        local_idx += 1
    return name_map


class _BodyNormalizer(ast.NodeTransformer):
    """Alpha-rename local bindings while preserving globals, attributes, and literals."""

    def __init__(self, name_map: dict[str, str], depth: int = 0) -> None:
        self._name_map = name_map
        self._depth = depth

    def _rename(self, name: str | None) -> str | None:
        if name is None:
            return None
        return self._name_map.get(name, name)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        node.id = self._name_map.get(node.id, node.id)
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        node.name = self._rename(node.name)
        self.generic_visit(node)
        return node

    def visit_MatchAs(self, node: ast.MatchAs) -> ast.AST:
        node.name = self._rename(node.name)
        self.generic_visit(node)
        return node

    def visit_MatchStar(self, node: ast.MatchStar) -> ast.AST:
        node.name = self._rename(node.name)
        return node

    def visit_MatchMapping(self, node: ast.MatchMapping) -> ast.AST:
        node.rest = self._rename(node.rest)
        self.generic_visit(node)
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        lambda_params = _extract_param_names(node.args)
        child_map = dict(self._name_map)
        for idx, pname in enumerate(lambda_params):
            child_map[pname] = f"$lp{self._depth}_{idx}"
        node.args.defaults = [self.visit(d) for d in node.args.defaults]
        node.args.kw_defaults = [
            self.visit(d) if d is not None else None for d in node.args.kw_defaults
        ]
        _rename_arguments_inplace(node.args, child_map)
        child_norm = _BodyNormalizer(child_map, depth=self._depth + 1)
        node.body = child_norm.visit(node.body)
        return node

    def _visit_nested_func(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.AST:
        node.name = self._name_map.get(node.name, node.name)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.args.defaults = [self.visit(d) for d in node.args.defaults]
        node.args.kw_defaults = [
            self.visit(d) if d is not None else None for d in node.args.kw_defaults
        ]
        nested_body = list(node.body)
        if nested_body and _is_docstring_stmt(nested_body[0]):
            nested_body = nested_body[1:]
        params = _extract_param_names(node.args)
        local_map = _collect_scope_locals(nested_body, params)
        child_map = dict(self._name_map)
        for orig, alias in local_map.items():
            child_map[orig] = f"$n{self._depth}_{alias[1:]}"
        _rename_arguments_inplace(node.args, child_map)
        child_norm = _BodyNormalizer(child_map, depth=self._depth + 1)
        node.body = [child_norm.visit(stmt) for stmt in nested_body]
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        return self._visit_nested_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self._visit_nested_func(node)


def _rename_arguments_inplace(args: ast.arguments, name_map: dict[str, str]) -> None:
    for arg in args.posonlyargs:
        arg.arg = name_map.get(arg.arg, arg.arg)
    for arg in args.args:
        arg.arg = name_map.get(arg.arg, arg.arg)
    if args.vararg is not None:
        args.vararg.arg = name_map.get(args.vararg.arg, args.vararg.arg)
    for arg in args.kwonlyargs:
        arg.arg = name_map.get(arg.arg, arg.arg)
    if args.kwarg is not None:
        args.kwarg.arg = name_map.get(args.kwarg.arg, args.kwarg.arg)


def _hash_normalized_body(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, int, int]:
    """Return (sha256_hex, body_node_count, body_stmt_count) for normalized function body."""
    raw_body = list(func_node.body)
    if raw_body and _is_docstring_stmt(raw_body[0]):
        raw_body = raw_body[1:]

    copied_body = copy.deepcopy(raw_body)
    param_names = _extract_param_names(func_node.args)
    name_map = _collect_scope_locals(copied_body, param_names)
    normalizer = _BodyNormalizer(name_map)
    norm_body = [normalizer.visit(stmt) for stmt in copied_body]
    mod = ast.Module(body=norm_body, type_ignores=[])
    dumped = ast.dump(mod, include_attributes=False)
    digest = hashlib.sha256(dumped.encode("utf-8")).hexdigest()
    node_count = sum(
        1 for n in ast.walk(mod) if not isinstance(n, (ast.Module, ast.expr_context))
    )
    return digest, node_count, len(norm_body)


def _compute_function_complexity(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> int:
    """Compute McCabe cyclomatic complexity for a single function body.

    McCabe formula: 1 + count of If / For / AsyncFor / While / ExceptHandler /
    With / AsyncWith / BoolOp branches (len(values) - 1) / IfExp /
    comprehension ifs (len(ifs)), plus non-wildcard match cases.
    Nested functions and classes are excluded so each symbol is measured independently.
    """
    complexity = 1
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(
            node,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.ExceptHandler,
                ast.With,
                ast.AsyncWith,
                ast.IfExp,
            ),
        ):
            complexity += 1
        elif isinstance(node, ast.BoolOp):
            complexity += max(0, len(node.values) - 1)
        elif isinstance(node, ast.comprehension):
            complexity += len(node.ifs)
        elif isinstance(node, ast.match_case):
            is_bare_wildcard = (
                isinstance(node.pattern, ast.MatchAs) and node.pattern.pattern is None
            )
            if node.guard is not None or not is_bare_wildcard:
                complexity += 1
        stack.extend(ast.iter_child_nodes(node))
    return complexity


def _collect_top_level_imports(
    tree: ast.Module,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Collect module-level imports (tracking TYPE_CHECKING guards separately)."""
    import_names: list[str] = []
    seen_names: set[str] = set()
    records: list[dict[str, Any]] = []

    def _add_display(name: str) -> None:
        if name and name not in seen_names:
            seen_names.add(name)
            import_names.append(name)

    def _visit_stmts(stmts: list[ast.stmt], in_type_checking: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    _add_display(alias.name)
                    records.append({
                        "kind": "import",
                        "module": alias.name,
                        "names": [],
                        "level": 0,
                        "lineno": stmt.lineno,
                        "type_checking": in_type_checking,
                    })
            elif isinstance(stmt, ast.ImportFrom):
                level = int(stmt.level or 0)
                mod = stmt.module or ""
                names = [alias.name for alias in stmt.names]
                prefix = "." * level
                if mod:
                    _add_display(f"{prefix}{mod}")
                else:
                    for name in names:
                        if name != "*":
                            _add_display(f"{prefix}{name}")
                records.append({
                    "kind": "from",
                    "module": mod,
                    "names": names,
                    "level": level,
                    "lineno": stmt.lineno,
                    "type_checking": in_type_checking,
                })
            elif isinstance(stmt, ast.If):
                tc = in_type_checking or _is_type_checking_guard(stmt.test)
                _visit_stmts(stmt.body, tc)
                _visit_stmts(stmt.orelse, in_type_checking)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _visit_stmts(stmt.body, in_type_checking)
                for handler in stmt.handlers:
                    _visit_stmts(handler.body, in_type_checking)
                _visit_stmts(stmt.orelse, in_type_checking)
                _visit_stmts(stmt.finalbody, in_type_checking)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_stmts(stmt.body, in_type_checking)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                _visit_stmts(stmt.body, in_type_checking)
                _visit_stmts(stmt.orelse, in_type_checking)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _visit_stmts(case.body, in_type_checking)
            # Deliberately skip FunctionDef, AsyncFunctionDef, ClassDef bodies:
            # lazy/method imports do not execute at module import time.

    _visit_stmts(tree.body, in_type_checking=False)
    return import_names, records


def _collect_functions(tree: ast.Module) -> list[dict[str, Any]]:
    """Collect all functions, methods, and nested functions in source order."""
    results: list[dict[str, Any]] = []

    def _walk_body(stmts: list[ast.stmt], scope: list[str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = ".".join([*scope, stmt.name]) if scope else stmt.name
                start = int(getattr(stmt, "lineno", 1) or 1)
                end = int(getattr(stmt, "end_lineno", start) or start)
                line_count = max(1, end - start + 1)
                complexity = _compute_function_complexity(stmt)
                body_hash, body_nodes, body_stmt_count = _hash_normalized_body(stmt)
                param_names = _extract_param_names(stmt.args)
                results.append({
                    "name": stmt.name,
                    "qualname": qualname,
                    "lineno": start,
                    "end_lineno": end,
                    "lines": line_count,
                    "complexity": complexity,
                    "is_async": isinstance(stmt, ast.AsyncFunctionDef),
                    "arg_count": len(param_names),
                    "body_hash": body_hash,
                    "body_nodes": body_nodes,
                    "body_stmt_count": body_stmt_count,
                })
                _walk_body(stmt.body, [*scope, stmt.name])
            elif isinstance(stmt, ast.ClassDef):
                _walk_body(stmt.body, [*scope, stmt.name])
            elif isinstance(stmt, ast.If):
                _walk_body(stmt.body, scope)
                _walk_body(stmt.orelse, scope)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _walk_body(stmt.body, scope)
                for handler in stmt.handlers:
                    _walk_body(handler.body, scope)
                _walk_body(stmt.orelse, scope)
                _walk_body(stmt.finalbody, scope)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _walk_body(stmt.body, scope)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                _walk_body(stmt.body, scope)
                _walk_body(stmt.orelse, scope)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _walk_body(case.body, scope)

    _walk_body(tree.body, [])
    return results


def _resolve_input_source(
    path_or_source: str | os.PathLike[str],
    display_name: str,
) -> tuple[str | None, str, str | None]:
    """Resolve file path or raw Python source -> (source_text, resolved_name, error)."""
    if isinstance(path_or_source, os.PathLike):
        file_path = Path(path_or_source)
        name = _normalize_display_path(display_name) if display_name else file_path.as_posix()
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            return None, name, f"Unable to read file: {exc}"
        text, dec_err = _decode_python_bytes(raw_bytes)
        return text, name, dec_err

    if not isinstance(path_or_source, str):
        name = _normalize_display_path(display_name) if display_name else "<source>"
        return None, name, f"Unsupported input type: {type(path_or_source).__name__}"

    is_existing_file = False
    if path_or_source and "\n" not in path_or_source and "\r" not in path_or_source and "\x00" not in path_or_source:
        try:
            candidate = Path(path_or_source)
            is_existing_file = candidate.is_file()
        except OSError:
            is_existing_file = False

    if is_existing_file:
        file_path = Path(path_or_source)
        name = _normalize_display_path(display_name) if display_name else file_path.as_posix()
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            return None, name, f"Unable to read file: {exc}"
        text, dec_err = _decode_python_bytes(raw_bytes)
        return text, name, dec_err

    name = _normalize_display_path(display_name) if display_name else "<source>"
    if "\x00" in path_or_source:
        return None, name, "Null byte encountered in Python source"
    return path_or_source, name, None


def analyze_python_file(
    path_or_source: str | os.PathLike[str],
    display_name: str = "",
) -> dict[str, Any]:
    """Analyze a single Python file path or source string via stdlib ``ast``.

    Returns per-function McCabe cyclomatic complexity, line lengths, total/code
    lines, top-level imports, and normalized AST-body SHA-256 hashes.
    """
    source, resolved_name, read_err = _resolve_input_source(path_or_source, display_name)
    if read_err is not None or source is None:
        return {
            "ok": False,
            "path": resolved_name,
            "error": read_err or "Empty or unreadable source",
            "error_line": None,
            "total_lines": 0,
            "code_lines": 0,
            "imports": [],
            "import_details": [],
            "functions": [],
            "max_complexity": 0,
            "avg_complexity": 0.0,
        }

    lines = source.splitlines()
    total_lines = len(lines)
    code_lines = sum(1 for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))

    try:
        tree = ast.parse(source, filename=resolved_name)
    except SyntaxError as exc:
        line_no = int(exc.lineno) if exc.lineno is not None else None
        msg = exc.msg or str(exc)
        err_text = f"SyntaxError at line {line_no}: {msg}" if line_no is not None else f"SyntaxError: {msg}"
        return {
            "ok": False,
            "path": resolved_name,
            "error": err_text,
            "error_line": line_no,
            "total_lines": total_lines,
            "code_lines": code_lines,
            "imports": [],
            "import_details": [],
            "functions": [],
            "max_complexity": 0,
            "avg_complexity": 0.0,
        }

    imports, import_details = _collect_top_level_imports(tree)
    functions = _collect_functions(tree)
    complexities = [fn["complexity"] for fn in functions]
    max_cx = max(complexities) if complexities else 0
    avg_cx = round(sum(complexities) / len(complexities), 2) if complexities else 0.0

    return {
        "ok": True,
        "path": resolved_name,
        "error": None,
        "error_line": None,
        "total_lines": total_lines,
        "code_lines": code_lines,
        "imports": imports,
        "import_details": import_details,
        "functions": functions,
        "max_complexity": max_cx,
        "avg_complexity": avg_cx,
    }


def _module_identity_from_relpath(rel_posix: str) -> tuple[str, list[str]]:
    """Map a project-relative POSIX path to (module_name, package_parts)."""
    p = rel_posix[:-3] if rel_posix.lower().endswith(".py") else rel_posix
    parts = [seg for seg in p.split("/") if seg]
    if not parts:
        return "", []
    if parts[-1] == "__init__":
        pkg_parts = parts[:-1]
        return ".".join(pkg_parts), pkg_parts
    return ".".join(parts), parts[:-1]


def _resolve_import_targets(
    record: dict[str, Any],
    package_parts: list[str],
    local_modules: set[str],
) -> list[str]:
    """Resolve an import AST record to local module names present in ``local_modules``."""
    if record.get("type_checking"):
        return []

    kind = record.get("kind")
    level = int(record.get("level") or 0)
    mod = str(record.get("module") or "")
    names = list(record.get("names") or [])
    targets: list[str] = []

    def _add_if_local(candidate: str) -> bool:
        if candidate and candidate in local_modules:
            if candidate not in targets:
                targets.append(candidate)
            return True
        return False

    if kind == "import":
        if not _add_if_local(mod) and "." in mod:
            # e.g. `import pkg.sub.symbol` where `pkg.sub` is local
            parts = mod.split(".")
            for cut in range(len(parts) - 1, 0, -1):
                if _add_if_local(".".join(parts[:cut])):
                    break
        return targets

    # `from ... import ...`
    if level > 0:
        up = level - 1
        if up > len(package_parts):
            return []
        base_parts = package_parts[: len(package_parts) - up]
    else:
        base_parts = []

    mod_parts = [p for p in mod.split(".") if p] if mod else []
    full_base = base_parts + mod_parts
    full_base_name = ".".join(full_base)

    if full_base_name:
        matched_child = False
        for name in names:
            if name == "*":
                continue
            child_name = f"{full_base_name}.{name}"
            if _add_if_local(child_name):
                matched_child = True
        if _add_if_local(full_base_name) or matched_child:
            return targets
        # Walk up parent packages if importing a symbol from a nested path
        for cut in range(len(full_base) - 1, 0, -1):
            if _add_if_local(".".join(full_base[:cut])):
                break
        return targets

    # Relative `from . import a, b` with module=""
    for name in names:
        if name == "*":
            continue
        candidate = ".".join([*base_parts, name])
        if not _add_if_local(candidate) and base_parts:
            _add_if_local(".".join(base_parts))
    return targets


def _tarjan_sccs(
    nodes: list[str],
    adj: dict[str, list[str]],
) -> list[list[str]]:
    """Iterative Tarjan strongly connected components algorithm."""
    node_set = set(nodes)
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for root in nodes:
        if root in indices:
            continue
        # Call stack entries: (node, neighbor_index)
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = lowlink[root] = index_counter
        index_counter += 1
        tarjan_stack.append(root)
        on_stack.add(root)

        while call_stack:
            v, ni = call_stack[-1]
            neighbors = adj.get(v, ())
            if ni < len(neighbors):
                call_stack[-1] = (v, ni + 1)
                w = neighbors[ni]
                if w not in node_set:
                    continue
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
    return sccs


def find_circular_imports(
    import_graph: dict[str, Iterable[str]],
    *,
    max_cycles: int = DEFAULT_MAX_CYCLES,
) -> list[list[str]]:
    """Detect all elementary directed cycles via Tarjan SCC + Johnson's DFS algorithm.

    Every cycle is returned in canonical order starting and ending at its
    lexicographically smallest module name, e.g. ``["a", "b", "a"]``.
    """
    nodes = sorted(import_graph.keys())
    node_set = set(nodes)
    adj: dict[str, list[str]] = {
        u: sorted({v for v in import_graph.get(u, ()) if v in node_set})
        for u in nodes
    }
    cycles: list[list[str]] = []

    for start_idx, start_node in enumerate(nodes):
        if len(cycles) >= max_cycles:
            break
        sub_nodes = nodes[start_idx:]
        sccs = _tarjan_sccs(sub_nodes, adj)
        target_scc: set[str] | None = None
        for comp in sccs:
            if start_node in comp:
                target_scc = set(comp)
                break
        if not target_scc:
            continue
        if len(target_scc) == 1 and start_node not in adj[start_node]:
            continue

        sub_adj = {
            u: [v for v in adj[u] if v in target_scc]
            for u in target_scc
        }
        blocked: set[str] = set()
        block_map: dict[str, set[str]] = defaultdict(set)
        path_stack: list[str] = []

        def _unblock(node: str) -> None:
            work = [node]
            while work:
                curr = work.pop()
                if curr in blocked:
                    blocked.remove(curr)
                    work.extend(block_map.pop(curr, ()))

        def _circuit(v: str) -> bool:
            if len(cycles) >= max_cycles:
                return False
            found_cycle = False
            path_stack.append(v)
            blocked.add(v)
            for w in sub_adj.get(v, ()):
                if len(cycles) >= max_cycles:
                    break
                if w == start_node:
                    cycles.append([*path_stack, start_node])
                    found_cycle = True
                elif w not in blocked:
                    if _circuit(w):
                        found_cycle = True
            if found_cycle:
                _unblock(v)
            else:
                for w in sub_adj.get(v, ()):
                    block_map[w].add(v)
            path_stack.pop()
            return found_cycle

        _circuit(start_node)

    cycles.sort()
    return cycles


def _discover_python_files(
    root_path: Path,
    files: Iterable[str | os.PathLike[str]] | None,
    exclude_dirs: frozenset[str],
) -> list[tuple[Path, str]]:
    """Collect deterministic (abs_path, display_rel_posix) pairs for analysis."""
    discovered: list[tuple[Path, str]] = []
    seen_display: set[str] = set()

    if files is not None:
        for raw in files:
            p = Path(raw)
            abs_p = p if p.is_absolute() else (root_path / p)
            try:
                resolved = abs_p.resolve()
                rel = resolved.relative_to(root_path).as_posix()
            except ValueError:
                resolved = abs_p
                rel = _normalize_display_path(str(raw))
            if rel not in seen_display:
                seen_display.add(rel)
                discovered.append((resolved, rel))
        discovered.sort(key=lambda item: item[1])
        return discovered

    if not root_path.exists():
        return []

    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if d not in exclude_dirs)
        for fname in sorted(filenames):
            if not fname.lower().endswith(".py"):
                continue
            abs_p = Path(dirpath) / fname
            rel = abs_p.relative_to(root_path).as_posix()
            if rel not in seen_display:
                seen_display.add(rel)
                discovered.append((abs_p, rel))

    discovered.sort(key=lambda item: item[1])
    return discovered


def analyze_project(
    root_dir: str | os.PathLike[str],
    files: Iterable[str | os.PathLike[str]] | None = None,
    *,
    exclude_dirs: Iterable[str] | None = None,
    complexity_threshold: int = DEFAULT_COMPLEXITY_THRESHOLD,
    blocking_complexity_threshold: int = DEFAULT_BLOCKING_COMPLEXITY_THRESHOLD,
    line_threshold: int = DEFAULT_LINE_THRESHOLD,
    blocking_line_threshold: int = DEFAULT_BLOCKING_LINE_THRESHOLD,
    min_duplicate_nodes: int = DEFAULT_MIN_DUPLICATE_NODES,
    max_cycles: int = DEFAULT_MAX_CYCLES,
) -> dict[str, Any]:
    """Scan a Python project and compute engineering health & technical debt metrics.

    Returns raw metrics (never fake composite scores) alongside flagged
    high-complexity/long functions, duplicate normalized AST function bodies,
    exact local circular import cycles, and a prioritized Technical Debt Queue.
    """
    root_path = Path(root_dir).resolve()
    excl = DEFAULT_EXCLUDE_DIRS if exclude_dirs is None else frozenset(exclude_dirs)
    targets = _discover_python_files(root_path, files, excl)

    file_reports: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    all_complexities: list[int] = []
    high_complexity_functions: list[dict[str, Any]] = []
    hash_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)

    module_to_file: dict[str, str] = {}
    file_module_info: list[tuple[str, list[str], dict[str, Any]]] = []

    total_lines = 0
    code_lines = 0
    parsed_count = 0
    failed_count = 0

    for abs_p, rel_posix in targets:
        report = analyze_python_file(abs_p, display_name=rel_posix)
        file_reports.append(report)
        total_lines += report["total_lines"]
        code_lines += report["code_lines"]

        if not report["ok"]:
            failed_count += 1
            parse_errors.append({
                "path": report["path"],
                "error": report["error"],
                "line": report["error_line"],
            })
            continue

        parsed_count += 1
        mod_name, pkg_parts = _module_identity_from_relpath(rel_posix)
        if mod_name:
            module_to_file[mod_name] = rel_posix
            file_module_info.append((mod_name, pkg_parts, report))

        for fn in report["functions"]:
            cx = fn["complexity"]
            ln = fn["lines"]
            all_complexities.append(cx)

            reasons: list[str] = []
            if cx > complexity_threshold:
                reasons.append("complexity")
            if ln > line_threshold:
                reasons.append("lines")
            if reasons:
                high_complexity_functions.append({
                    "path": report["path"],
                    "symbol": fn["qualname"],
                    "name": fn["name"],
                    "lineno": fn["lineno"],
                    "end_lineno": fn["end_lineno"],
                    "lines": ln,
                    "complexity": cx,
                    "reasons": reasons,
                })

            if fn["body_nodes"] >= min_duplicate_nodes:
                hash_buckets[fn["body_hash"]].append({
                    "path": report["path"],
                    "symbol": fn["qualname"],
                    "name": fn["name"],
                    "lineno": fn["lineno"],
                    "end_lineno": fn["end_lineno"],
                    "lines": ln,
                    "complexity": cx,
                    "body_nodes": fn["body_nodes"],
                })

    max_complexity = max(all_complexities) if all_complexities else 0
    avg_complexity = (
        round(sum(all_complexities) / len(all_complexities), 2)
        if all_complexities
        else 0.0
    )

    high_complexity_functions.sort(
        key=lambda item: (-item["complexity"], -item["lines"], item["path"], item["lineno"])
    )

    duplicate_functions: list[dict[str, Any]] = []
    for body_hash, locations in hash_buckets.items():
        if len(locations) < 2:
            continue
        sorted_locs = sorted(locations, key=lambda loc: (loc["path"], loc["lineno"], loc["symbol"]))
        duplicate_functions.append({
            "body_hash": body_hash,
            "count": len(sorted_locs),
            "body_nodes": sorted_locs[0]["body_nodes"],
            "locations": [
                {
                    "path": loc["path"],
                    "symbol": loc["symbol"],
                    "lineno": loc["lineno"],
                    "end_lineno": loc["end_lineno"],
                    "lines": loc["lines"],
                    "complexity": loc["complexity"],
                }
                for loc in sorted_locs
            ],
        })
    duplicate_functions.sort(
        key=lambda grp: (-grp["count"], -grp["body_nodes"], grp["locations"][0]["path"], grp["locations"][0]["lineno"])
    )

    # Local module import graph & exact DFS/Johnson cycle detection
    local_modules = set(module_to_file.keys())
    import_graph: dict[str, list[str]] = {mod: [] for mod in sorted(local_modules)}
    for mod_name, pkg_parts, report in file_module_info:
        edges: set[str] = set()
        for rec in report["import_details"]:
            for target in _resolve_import_targets(rec, pkg_parts, local_modules):
                edges.add(target)
        import_graph[mod_name] = sorted(edges)

    raw_cycles = find_circular_imports(import_graph, max_cycles=max_cycles)
    circular_imports: list[dict[str, Any]] = [
        {
            "cycle": cycle,
            "files": [module_to_file[m] for m in cycle[:-1] if m in module_to_file],
            "length": max(1, len(cycle) - 1),
        }
        for cycle in raw_cycles
    ]

    # Build structured Technical Debt Queue items
    debt_items: list[dict[str, Any]] = []

    for err in parse_errors:
        debt_items.append({
            "severity": "blocking",
            "category": "syntax_error",
            "path": err["path"],
            "symbol": "",
            "message": f"Python syntax/read error in {err['path']}: {err['error']}",
            "metric": {"line": err["line"]},
        })

    for cyc in circular_imports:
        chain = " -> ".join(cyc["cycle"])
        first_path = cyc["files"][0] if cyc["files"] else ""
        debt_items.append({
            "severity": "blocking",
            "category": "circular_import",
            "path": first_path,
            "symbol": chain,
            "message": f"Circular import cycle detected: {chain}",
            "metric": {
                "cycle_length": cyc["length"],
                "cycle": cyc["cycle"],
                "files": cyc["files"],
            },
        })

    for fn in high_complexity_functions:
        if fn["complexity"] > complexity_threshold:
            sev = "blocking" if fn["complexity"] > blocking_complexity_threshold else "advisory"
            debt_items.append({
                "severity": sev,
                "category": "high_complexity",
                "path": fn["path"],
                "symbol": fn["symbol"],
                "message": (
                    f"Function {fn['symbol']} has cyclomatic complexity {fn['complexity']} "
                    f"(threshold > {complexity_threshold})"
                ),
                "metric": {
                    "complexity": fn["complexity"],
                    "threshold": complexity_threshold,
                    "blocking_threshold": blocking_complexity_threshold,
                    "lineno": fn["lineno"],
                    "lines": fn["lines"],
                },
            })
        if fn["lines"] > line_threshold:
            sev = "blocking" if fn["lines"] > blocking_line_threshold else "advisory"
            debt_items.append({
                "severity": sev,
                "category": "long_function",
                "path": fn["path"],
                "symbol": fn["symbol"],
                "message": (
                    f"Function {fn['symbol']} is {fn['lines']} lines long "
                    f"(threshold > {line_threshold})"
                ),
                "metric": {
                    "lines": fn["lines"],
                    "threshold": line_threshold,
                    "blocking_threshold": blocking_line_threshold,
                    "lineno": fn["lineno"],
                    "complexity": fn["complexity"],
                },
            })

    for grp in duplicate_functions:
        first = grp["locations"][0]
        peers = ", ".join(f"{loc['path']}:{loc['symbol']}@L{loc['lineno']}" for loc in grp["locations"])
        debt_items.append({
            "severity": "advisory",
            "category": "duplicate_function",
            "path": first["path"],
            "symbol": first["symbol"],
            "message": (
                f"Duplicate normalized AST body shared by {grp['count']} functions: {peers}"
            ),
            "metric": {
                "count": grp["count"],
                "body_hash": grp["body_hash"],
                "body_nodes": grp["body_nodes"],
                "locations": grp["locations"],
            },
        })

    def _debt_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        sev_rank = 0 if item["severity"] == "blocking" else 1
        cat_rank = _CATEGORY_ORDER.get(item["category"], 99)
        metric = item["metric"]
        magnitude = (
            metric.get("complexity")
            or metric.get("lines")
            or metric.get("cycle_length")
            or metric.get("count")
            or 0
        )
        return (sev_rank, cat_rank, -int(magnitude), item["path"], item["symbol"])

    debt_items.sort(key=_debt_sort_key)

    blocking_count = sum(1 for item in debt_items if item["severity"] == "blocking")
    advisory_count = len(debt_items) - blocking_count

    summary = {
        "files_scanned": len(file_reports),
        "files_parsed": parsed_count,
        "files_failed": failed_count,
        "total_lines": total_lines,
        "code_lines": code_lines,
        "total_functions": len(all_complexities),
        "max_complexity": max_complexity,
        "avg_complexity": avg_complexity,
        "high_complexity_count": len(high_complexity_functions),
        "duplicate_group_count": len(duplicate_functions),
        "duplicate_function_count": sum(grp["count"] for grp in duplicate_functions),
        "circular_import_count": len(circular_imports),
        "debt_total": len(debt_items),
        "debt_blocking": blocking_count,
        "debt_advisory": advisory_count,
        "thresholds": {
            "complexity_advisory": complexity_threshold,
            "complexity_blocking": blocking_complexity_threshold,
            "lines_advisory": line_threshold,
            "lines_blocking": blocking_line_threshold,
            "min_duplicate_nodes": min_duplicate_nodes,
        },
    }

    return {
        "root_dir": root_path.as_posix(),
        "files": file_reports,
        "max_complexity": max_complexity,
        "avg_complexity": avg_complexity,
        "high_complexity_functions": high_complexity_functions,
        "duplicate_functions": duplicate_functions,
        "circular_imports": circular_imports,
        "debt_items": debt_items,
        "errors": parse_errors,
        "import_graph": import_graph,
        "summary": summary,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Synapse V2.1 Engineering Health & Technical Debt Analyzer"
    )
    parser.add_argument(
        "root_dir",
        nargs="?",
        default=".",
        help="Project root directory to scan (default: current directory)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON report to stdout",
    )
    args = parser.parse_args(argv)
    report = analyze_project(args.root_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s = report["summary"]
        print(
            f"Code Health ({report['root_dir']}): "
            f"files={s['files_parsed']}/{s['files_scanned']} (failed={s['files_failed']}), "
            f"lines={s['total_lines']} (code={s['code_lines']}), "
            f"functions={s['total_functions']}, "
            f"complexity max={s['max_complexity']} avg={s['avg_complexity']}, "
            f"high_cx={s['high_complexity_count']}, "
            f"dup_groups={s['duplicate_group_count']}, "
            f"cycles={s['circular_import_count']}, "
            f"debt={s['debt_total']} (blocking={s['debt_blocking']}, advisory={s['debt_advisory']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
