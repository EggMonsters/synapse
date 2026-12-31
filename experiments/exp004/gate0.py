"""EXP-004 Gate-0 verifier: CSV balance, DAG validation, leakage checks, and offline cache invalidation."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import experiments.common.checkpoint as checkpoint_mod
import experiments.common.sandbox as sandbox_mod
import synapse_core.cache.artifact_cache as artifact_cache
import synapse_core.cache.prefix as prefix_mod
import synapse_core.context.assembler as context_assembler
from experiments.common.checkpoint import ResumeMismatchError, git_head_sha, sha256_file, sha256_text, utc_now
from experiments.common.sandbox import SandboxExecutionError, SandboxUnavailableError
from synapse_core.common import get_repo_root

CHECKPOINT_SCHEMA_VERSION = "exp004.checkpoint.v2"
VALID_C_ARMS = ("N", "C001", "C101", "C011", "C111", "D", "W", "G", "L0", "L1")

ROOT = get_repo_root()
EXP004_DIR = ROOT / "benchmarks" / "exp004"
TASKS_CSV = EXP004_DIR / "tasks.csv"
BLOCKS_CSV = EXP004_DIR / "blocks.csv"
PROBLEMS_DIR = EXP004_DIR / "problems"
PROTOCOL_VERSION = "exp004.v1"

PILOT_R_PROBES: dict[str, dict[str, str]] = {
    "LOG": {
        "id": "PILOT_LOG_R",
        "family": "LOG",
        "kind": "review",
        "cue": "explicit",
        "prompt": "审查默认条数是否符合 3 条的约定，给出实际数字和结论。",
        "oracle": "v0=5 不符合；v1=3 符合。",
        "v0": "def top():\n    return 5\n",
        "v1": "def top():\n    return 3\n",
    },
    "FLOW": {
        "id": "PILOT_FLOW_R",
        "family": "FLOW",
        "kind": "docs",
        "cue": "implicit",
        "prompt": "给使用者写一句提示，当前最多能尝试几次？",
        "oracle": "v0=2 次；v1=4 次。",
        "v0": "def attempts():\n    return 2\n",
        "v1": "def attempts():\n    return 4\n",
    },
}

K_FIXED_QUESTIONS: list[tuple[str, str]] = [
    ("entry_file", "仅用一句话指出本工程的入口文件或主包路径，不要写代码。"),
    ("public_functions", "仅列出本工程公开导出或主要模块中的 2 个核心函数/类名，不要写代码。"),
    ("error_types", "本工程在非法输入时应抛出哪种标准异常类型？只答异常名。"),
    ("default_values", "指出本工程契约中的一个关键默认参数或空输入返回值，只用一句话。"),
]

_LEAK_PATTERNS = (
    re.compile(r"#\s*defect\b", re.IGNORECASE),
    re.compile(r"#\s*bug\s*\d*\s*:", re.IGNORECASE),
    re.compile(r"\bhidden_tests\b"),
)

_UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+(.+)$", re.MULTILINE)
_FILE_HEADER_RE = re.compile(
    r"^\s*(?:###\s*FILE:|FILE:)\s*([A-Za-z0-9_./\\-]+\.py)\s*$",
    re.MULTILINE,
)


def load_tasks_csv(path: Path = TASKS_CSV) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_blocks_csv(path: Path = BLOCKS_CSV) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def sanitize_starter_source(text: str) -> str:
    """Strip inline '# defect ...' comments from legacy pilot starter code."""
    cleaned_lines = []
    for line in text.splitlines():
        line = re.sub(r"\s*#\s*defect\b.*$", "", line, flags=re.IGNORECASE)
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines) + ("\n" if text.endswith("\n") else "")


def validate_csv_tables() -> dict[str, Any]:
    errors: list[str] = []
    tasks = load_tasks_csv()
    blocks = load_blocks_csv()

    if len(tasks) != 50:
        errors.append(f"tasks.csv 应包含 50 行，实际 {len(tasks)}")
    ids = [t["id"] for t in tasks]
    if len(set(ids)) != len(ids):
        errors.append("tasks.csv 存在重复 id")
    kinds = Counter(t["kind"] for t in tasks)
    for k in ("code", "fix", "review", "docs", "plan"):
        if kinds[k] != 10:
            errors.append(f"tasks.csv 类型 {k} 应为 10 题，实际 {kinds[k]}")
    cues = Counter(t["cue"] for t in tasks)
    if cues["explicit"] != 25 or cues["implicit"] != 25:
        errors.append(f"tasks.csv 显隐题应各 25 题，实际 {dict(cues)}")

    main_blocks = [b for b in blocks if b["stage"] == "main"]
    pilot_blocks = [b for b in blocks if b["stage"] == "pilot"]
    if len(pilot_blocks) != 2:
        errors.append(f"blocks.csv pilot 行数应为 2，实际 {len(pilot_blocks)}")
    if len(main_blocks) != 100:
        errors.append(f"blocks.csv main 行数应为 100，实际 {len(main_blocks)}")

    pos_counts = {g: Counter() for g in ("N", "C001", "C101", "C011", "C111")}
    for b in main_blocks:
        order = b["C_order"].split()
        if len(order) != 5 or set(order) != set(pos_counts.keys()):
            errors.append(f"blocks.csv 无效 C_order: {b['C_order']}")
            continue
        for pos, grp in enumerate(order, 1):
            pos_counts[grp][pos] += 1
    for grp, cnts in pos_counts.items():
        if any(cnts[p] != 20 for p in range(1, 6)):
            errors.append(f"blocks.csv C_order 位置不均衡: {grp}={dict(cnts)}")

    return {
        "ok": not errors,
        "tasks_count": len(tasks),
        "blocks_count": len(blocks),
        "tasks_sha256": sha256_file(TASKS_CSV)[:16],
        "blocks_sha256": sha256_file(BLOCKS_CSV)[:16],
        "errors": errors,
    }


def _validate_dag(modules: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    refs = [m.get("ref") for m in modules]
    if len(refs) != len(set(refs)):
        errors.append("modules 中存在重复 ref")
        return errors
    ref_set = set(refs)
    indeg = {r: 0 for r in refs}
    adj: dict[str, list[str]] = {r: [] for r in refs}
    for m in modules:
        r = m["ref"]
        for dep in m.get("depends_on") or []:
            if dep not in ref_set:
                errors.append(f"模块 {r} 依赖未知 ref: {dep}")
            elif dep == r:
                errors.append(f"模块 {r} 存在自依赖")
            else:
                adj[dep].append(r)
                indeg[r] += 1
    queue = [r for r in refs if indeg[r] == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(refs):
        errors.append("modules DAG 存在环")
    return errors


def _run_unittest_in_dir(
    work_dir: Path,
    test_subdir: str,
    timeout: int = 30,
    *,
    exec_mode: str = "trusted_repo",
    docker_image: str = "python:3.12-slim",
    check_sandbox_fn=None,
    which_fn=None,
    run_fn=None,
) -> dict[str, Any]:
    """Run unittest discovery with strict env scrubbing or container isolation."""
    if exec_mode == "export_only":
        raise ValueError("export_only 模式禁止自动执行模型代码")
    if exec_mode not in ("trusted_repo", "sandbox", "unsafe_host"):
        raise ValueError(f"不支持的执行模式: {exec_mode}")

    which_callable = which_fn or shutil.which
    run_callable = run_fn or subprocess.run
    sandbox_checker = check_sandbox_fn or (
        lambda img: sandbox_mod.check_sandbox_available(img, which_fn=which_callable, run_fn=run_callable)
    )

    t0 = time.monotonic()
    if exec_mode == "sandbox":
        avail, reason = sandbox_checker(docker_image)
        if not avail:
            raise SandboxUnavailableError(
                f"未检测到可用容器隔离环境（{reason}）；默认停止自动执行模型生成代码。"
                "请配置 Docker 沙箱，或使用 --exec-mode export-only 仅导出交付物供人工审查。"
            )
        docker_bin = which_callable("docker") or "docker"
        cmd = [
            docker_bin, "run", "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=64",
            "--user=65534:65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "-v", f"{work_dir.resolve()}:/work:ro",
            "-w", "/work",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONNOUSERSITE=1",
            "-e", "PYTHONUTF8=1",
            "-e", "TMPDIR=/tmp",
            docker_image,
            "python", "-I", "-m", "unittest", "discover", "-s", test_subdir, "-t", "/work", "-v",
        ]
        res = run_callable(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="exp004_exec_tmp_") as exec_tmp_str:
            env = sandbox_mod.build_sanitized_subprocess_env(Path(exec_tmp_str))
            cmd = [sys.executable, "-I", "-m", "unittest", "discover", "-s", test_subdir, "-t", ".", "-v"]
            res = run_callable(
                cmd,
                cwd=str(work_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )

    elapsed_ms = round((time.monotonic() - t0) * 1000)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    m = _UNITTEST_RAN_RE.search(combined)
    ran = int(m.group(1)) if m else 0
    failed_tests = [match.group(1).strip() for match in _UNITTEST_FAIL_RE.finditer(combined)]
    if exec_mode in ("sandbox", "unsafe_host") and ran == 0:
        raise SandboxExecutionError(
            f"评测未执行任何测试（exit={res.returncode}, ran=0）：{combined.strip()[:400]}"
        )
    return {
        "ok": res.returncode == 0 and ran > 0,
        "returncode": res.returncode,
        "ran": ran,
        "ms": elapsed_ms,
        "exec_mode": exec_mode,
        "failed_tests": failed_tests,
        "tail": combined.strip()[-1200:],
    }


def _validate_problem_ids(problem_ids: list[str]) -> list[str]:
    if not problem_ids:
        raise ValueError("题目列表不能为空")
    seen: set[str] = set()
    validated: list[str] = []
    for pid in problem_ids:
        p = pid.strip()
        if not p:
            raise ValueError("题目列表包含空题号")
        if p in seen:
            raise ValueError(f"题目列表存在重复题号: {p}")
        pdir = PROBLEMS_DIR / p
        if not (pdir / "manifest.json").is_file():
            raise ValueError(f"未知或无效题目 ID: {p}（缺少 {pdir / 'manifest.json'}）")
        seen.add(p)
        validated.append(p)
    return validated


def _compute_problem_digest(problem_id: str) -> dict[str, str]:
    pdir = PROBLEMS_DIR / problem_id
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"未知或无效题目 ID: {problem_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    h = hashlib.sha256()
    for rel_root in ("manifest.json", "starter", "public_tests", "hidden_tests"):
        target = pdir / rel_root
        if target.is_file():
            h.update(rel_root.encode("utf-8") + b"\0" + target.read_bytes() + b"\0")
        elif target.is_dir():
            for fp in sorted(target.rglob("*")):
                if fp.is_file() and "__pycache__" not in fp.parts and fp.suffix != ".pyc":
                    rel = fp.relative_to(pdir).as_posix()
                    h.update(rel.encode("utf-8") + b"\0" + fp.read_bytes() + b"\0")
    return {
        "version": str(manifest.get("problem_version", "1.0")),
        "digest": h.hexdigest()[:24],
    }


def _compute_probe_digest(probe: dict[str, Any]) -> str:
    payload = {
        "id": probe.get("id"),
        "kind": probe.get("kind"),
        "prompt": probe.get("prompt"),
        "v0": probe.get("v0"),
        "v1": probe.get("v1"),
    }
    return sha256_text(json.dumps(payload, sort_keys=True, ensure_ascii=False))[:24]


def _validate_resume_checkpoint(
    prev_block: dict[str, Any],
    expected_meta: dict[str, Any],
    cp_file: Path,
) -> None:
    meta = prev_block.get("checkpoint_meta")
    if not isinstance(meta, dict) or meta.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 缺少可验证的 {CHECKPOINT_SCHEMA_VERSION} 元数据（旧格式文件仅作只读归档，禁止直接续跑或覆盖）"
        )
    mismatches: list[str] = []
    for key, exp_val in expected_meta.items():
        got_val = meta.get(key)
        if got_val != exp_val:
            mismatches.append(f"{key}: checkpoint={got_val!r} != current={exp_val!r}")
    if mismatches:
        raise ResumeMismatchError(
            f"检查点 {cp_file} 与当前实验配置不匹配，已拒绝续跑并保留原文件：" + "; ".join(mismatches[:6])
        )


def _check_leakage(starter_dir: Path, public_contract: str, oracle_text: str) -> list[str]:
    findings: list[str] = []
    for p in sorted(starter_dir.rglob("*.py")):
        txt = p.read_text(encoding="utf-8")
        for pat in _LEAK_PATTERNS:
            if pat.search(txt):
                findings.append(f"starter 泄漏标记 {pat.pattern} 出现在 {p.relative_to(starter_dir).as_posix()}")
        if oracle_text and len(oracle_text) >= 12 and oracle_text in txt:
            findings.append(f"starter 包含 verbatim oracle 文本: {p.relative_to(starter_dir).as_posix()}")
    for pat in _LEAK_PATTERNS:
        if pat.search(public_contract):
            findings.append(f"public_contract 包含泄漏标记 {pat.pattern}")
    if oracle_text and len(oracle_text) >= 12 and oracle_text in public_contract:
        findings.append("public_contract 包含 verbatim oracle 文本")
    return findings


def validate_problem_package(problem_dir: Path, task_row: dict[str, str] | None = None) -> dict[str, Any]:
    errors: list[str] = []
    manifest_path = problem_dir / "manifest.json"
    if not manifest_path.is_file():
        return {"id": problem_dir.name, "ok": False, "errors": ["缺少 manifest.json"]}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"id": problem_dir.name, "ok": False, "errors": [f"manifest.json 解析失败: {exc}"]}

    pid = manifest.get("id") or problem_dir.name
    pkg = manifest.get("package") or ""
    modules = manifest.get("modules") or []
    mod_count = manifest.get("module_count")

    if task_row is not None:
        if manifest.get("id") != task_row["id"]:
            errors.append(f"manifest.id={manifest.get('id')} != csv {task_row['id']}")
        if manifest.get("family") != task_row["family"]:
            errors.append(f"manifest.family={manifest.get('family')} != csv {task_row['family']}")
        if manifest.get("kind") != task_row["kind"]:
            errors.append(f"manifest.kind={manifest.get('kind')} != csv {task_row['kind']}")
        if manifest.get("cue") != task_row["cue"]:
            errors.append(f"manifest.cue={manifest.get('cue')} != csv {task_row['cue']}")
        if int(mod_count or 0) != int(task_row["modules"]):
            errors.append(f"manifest.module_count={mod_count} != csv {task_row['modules']}")
        if (manifest.get("prompt") or "").strip() != task_row["prompt"].strip():
            errors.append("manifest.prompt 与 tasks.csv 不一致")

    if len(modules) != mod_count:
        errors.append(f"modules 长度 {len(modules)} != module_count {mod_count}")
    errors.extend(_validate_dag(modules))

    starter_dir = problem_dir / "starter"
    ref_dir = problem_dir / "reference"
    pub_dir = problem_dir / "public_tests"
    hid_dir = problem_dir / "hidden_tests"
    for dname, dpath in (("starter", starter_dir), ("reference", ref_dir),
                         ("public_tests", pub_dir), ("hidden_tests", hid_dir)):
        if not dpath.is_dir():
            errors.append(f"缺少目录 {dname}/")

    if not errors:
        for m in modules:
            rel = m["file"]
            if not (starter_dir / rel).is_file():
                errors.append(f"starter 缺少模块文件: {rel}")
            if not (ref_dir / rel).is_file():
                errors.append(f"reference 缺少模块文件: {rel}")

        if pkg:
            starter_mods = [p for p in (starter_dir / pkg).glob("*.py") if p.name != "__init__.py"]
            ref_mods = [p for p in (ref_dir / pkg).glob("*.py") if p.name != "__init__.py"]
            if len(starter_mods) != mod_count:
                errors.append(f"starter/{pkg} 实现模块数 {len(starter_mods)} != {mod_count}")
            if len(ref_mods) != mod_count:
                errors.append(f"reference/{pkg} 实现模块数 {len(ref_mods)} != {mod_count}")

        oracle_text = (task_row or {}).get("oracle", "")
        errors.extend(_check_leakage(starter_dir, manifest.get("public_contract", ""), oracle_text))

    min_pub = int(manifest.get("min_public_tests", 3))
    min_hid = int(manifest.get("min_hidden_tests", 6))
    starter_hid = {"ok": None, "ran": 0}
    ref_pub = {"ok": None, "ran": 0}
    ref_hid = {"ok": None, "ran": 0}

    if not errors:
        with tempfile.TemporaryDirectory(prefix=f"exp004_g0_{pid}_") as tmp:
            tmp_path = Path(tmp)
            s_work = tmp_path / "starter_check"
            shutil.copytree(starter_dir, s_work)
            shutil.copytree(hid_dir, s_work / "hidden_tests")
            starter_hid = _run_unittest_in_dir(s_work, "hidden_tests")
            if starter_hid["ran"] < min_hid:
                errors.append(f"starter 隐藏测试发现数不足: {starter_hid['ran']} < {min_hid}")
            if starter_hid["returncode"] == 0:
                errors.append("starter 居然通过了 hidden_tests（测试未抓到缺失/缺陷！）")

            r_work = tmp_path / "ref_check"
            shutil.copytree(ref_dir, r_work)
            shutil.copytree(pub_dir, r_work / "public_tests")
            shutil.copytree(hid_dir, r_work / "hidden_tests")
            ref_pub = _run_unittest_in_dir(r_work, "public_tests")
            if not ref_pub["ok"] or ref_pub["ran"] < min_pub:
                errors.append(f"reference public_tests 未全通: ran={ref_pub['ran']} rc={ref_pub['returncode']}\n{ref_pub['tail']}")
            ref_hid = _run_unittest_in_dir(r_work, "hidden_tests")
            if not ref_hid["ok"] or ref_hid["ran"] < min_hid:
                errors.append(f"reference hidden_tests 未全通: ran={ref_hid['ran']} rc={ref_hid['returncode']}\n{ref_hid['tail']}")

    return {
        "id": pid,
        "family": manifest.get("family"),
        "kind": manifest.get("kind"),
        "module_count": mod_count,
        "package": pkg,
        "ok": not errors,
        "starter_hidden_ran": starter_hid["ran"],
        "starter_hidden_failed": (starter_hid.get("returncode") not in (None, 0)),
        "ref_public_ran": ref_pub["ran"],
        "ref_hidden_ran": ref_hid["ran"],
        "errors": errors,
    }


def run_gate0(problem_ids: list[str] | None = None) -> dict[str, Any]:
    csv_check = validate_csv_tables()
    tasks_by_id = {t["id"]: t for t in load_tasks_csv()}
    target_ids = problem_ids or [f"C{i:02d}" for i in range(1, 21)]
    results = []
    for pid in target_ids:
        pdir = PROBLEMS_DIR / pid
        results.append(validate_problem_package(pdir, tasks_by_id.get(pid)))
    offline_r = run_pilot_r_offline()
    all_ok = csv_check["ok"] and offline_r["ok"] and all(r["ok"] for r in results)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "timestamp": utc_now(),
        "git_sha": git_head_sha(),
        "ok": all_ok,
        "csv_check": csv_check,
        "offline_r_fingerprint_check": offline_r,
        "problems_total": len(results),
        "problems_passed": sum(1 for r in results if r["ok"]),
        "problems": results,
    }


def run_pilot_r_offline() -> dict[str, Any]:
    """Model-free verification that cache_manager invalidates stale artifacts
    when disk files mutate even if query key and context_hash stay unchanged.
    """
    tasks = [t for t in load_tasks_csv() if t["id"].startswith("R")]
    probes = list(PILOT_R_PROBES.values()) + tasks
    cases: list[dict[str, Any]] = []
    errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="exp004_r_offline_") as tmp:
        tmp_root = Path(tmp)
        db = sqlite3.connect(":memory:")
        artifact_cache.init(db)

        for idx, probe in enumerate(probes, 1):
            pid = probe["id"]
            probe_dir = tmp_root / pid
            probe_dir.mkdir(parents=True, exist_ok=True)
            probe_file = probe_dir / "probe.py"
            v0_src = (probe.get("v0") or "").strip() + "\n"
            v1_src = (probe.get("v1") or "").strip() + "\n"
            probe_file.write_text(v0_src, encoding="utf-8")

            ctx_v0, _ = context_assembler.assemble_files(["probe.py"], base_dir=probe_dir)
            norm_ctx = prefix_mod.normalize_context(ctx_v0)
            ctx_hash = prefix_mod.context_hash(norm_ctx)
            task = {
                "id": idx,
                "project": f"exp004_r_offline_{pid}",
                "kind": probe["kind"],
                "prompt": probe["prompt"],
                "checks": "",
                "context": norm_ctx,
                "context_hash": ctx_hash,
                "read_files": json.dumps(["probe.py"]),
                "model": "offline-sim-model",
                "revision": "rev1",
                "output": f"VERIFIED_V0_ANSWER_FOR_{pid}",
                "no_cache": 0,
                "lab": 0,
                "parent": None,
            }
            key = artifact_cache.store_artifact(db, task, base_dir=probe_dir)
            hit_unchanged = artifact_cache.lookup_artifact(db, task, base_dir=probe_dir)

            probe_file.write_text(v1_src, encoding="utf-8")
            hit_after_mutation = artifact_cache.lookup_artifact(db, task, base_dir=probe_dir)

            ok = bool(key) and (hit_unchanged is not None) and (hit_after_mutation is None)
            if not ok:
                errors.append(
                    f"{pid}: key={bool(key)} unchanged_hit={hit_unchanged is not None} "
                    f"stale_after_v1={hit_after_mutation is not None}"
                )
            cases.append({
                "id": pid,
                "kind": probe["kind"],
                "unchanged_hit": hit_unchanged is not None,
                "invalidated_on_v1": hit_after_mutation is None,
                "ok": ok,
            })
        db.close()

    return {
        "ok": not errors,
        "total_probes": len(cases),
        "passed_probes": sum(1 for c in cases if c["ok"]),
        "errors": errors,
        "cases": cases,
    }


