"""EXP-005 hardened Docker pytest evaluator and output parser."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import experiments.exp005.policy as policy_mod
from experiments.common.sandbox import to_wsl_path

DEFAULT_EXP005_IMAGE = "synapse-exp005:py312-rc"

_PYTEST_FAILED_SUMMARY_RE = re.compile(
    r"^(?:FAILED|ERROR)\s+(\S+::\S+)\s*-\s*([A-Za-z_][A-Za-z0-9_.]*)(?::|\s|$)",
    re.MULTILINE,
)
_PYTEST_EXC_LINE_RE = re.compile(r"^E\s+([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Failure))\b", re.MULTILINE)

_DOCKER_INFRA_EXIT_CODES = frozenset({125, 126, 127, 137})
_COLLECTION_MARKERS = (
    "ERROR collecting ",
    "SyntaxError:",
    "IndentationError:",
    "TabError:",
    "ImportError:",
    "ModuleNotFoundError:",
    "NameError:",
    "AttributeError:",
    "TypeError:",
    "interrupted:",
)


class Exp005InfraError(policy_mod.EvaluationError):
    """Sandbox, container, or host infrastructure fault (not a scored model failure)."""


class Exp005SafetyHalt(RuntimeError):
    """Protocol safety violation (stale cache acceptance, disallowed write, or tampering)."""


def parse_pytest_output(text: str, returncode: int) -> dict[str, Any]:
    """Parse verbose pytest output into structured case statuses and normalized (test_id, exc_type) failures."""
    cases: dict[str, str] = {}
    for ln in (text or "").splitlines():
        if not ln.startswith("test") or "::" not in ln:
            continue
        for state in ("PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"):
            marker = " " + state
            if marker in ln:
                cases[ln.split(marker, 1)[0]] = state
                break

    exc_by_node: dict[str, str] = {}
    for m in _PYTEST_FAILED_SUMMARY_RE.finditer(text or ""):
        exc_by_node[m.group(1)] = m.group(2)

    fallback_exc = "AssertionError"
    exc_match = _PYTEST_EXC_LINE_RE.search(text or "")
    if exc_match:
        fallback_exc = exc_match.group(1)

    failure_nodes = sorted(k for k, v in cases.items() if v in ("FAILED", "ERROR"))
    normalized_failures = tuple(
        (node, exc_by_node.get(node, fallback_exc))
        for node in failure_nodes
    )
    has_collection_error = (
        returncode not in _DOCKER_INFRA_EXIT_CODES
        and (
            "ERROR collecting " in (text or "")
            or (len(cases) == 0 and any(marker in (text or "") for marker in _COLLECTION_MARKERS))
        )
    )
    return {
        "returncode": returncode,
        "cases": cases,
        "failures": normalized_failures,
        "tests_run": len(cases),
        "has_collection_error": has_collection_error,
        "has_error_status": ("ERROR " in (text or "")) or any(v == "ERROR" for v in cases.values()),
    }


def _detect_src_package(work_dir: Path) -> str:
    src_dir = work_dir / "src"
    if not src_dir.is_dir():
        raise Exp005InfraError(f"工作区缺少 src/ 目录: {work_dir}")
    for entry in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__" and not entry.name.endswith(".egg-info"):
            return entry.name
    raise Exp005InfraError(f"工作区 src/ 下未找到有效 Python 包: {work_dir}")


class DockerSandboxEvaluator:
    """Runs public or isolated private pytest checks inside the pinned EXP-005 Docker image."""

    _PROBE_SCRIPT = (
        "import sys, pytest, importlib\n"
        "from pathlib import Path\n"
        "module = importlib.import_module(sys.argv[1])\n"
        "assert Path(module.__file__).is_relative_to('/work/src'), module\n"
        "raise SystemExit(pytest.main(sys.argv[2:]))\n"
    )

    def __init__(
        self,
        *,
        image_ref: str = DEFAULT_EXP005_IMAGE,
        expected_image_digest: str = "",
        docker_via_wsl: str = "",
    ) -> None:
        self.image_ref = image_ref
        self.expected_image_digest = expected_image_digest
        self.docker_via_wsl = docker_via_wsl.strip()

    def _docker_prefix(self) -> list[str]:
        if self.docker_via_wsl:
            wsl_bin = shutil.which("wsl")
            if not wsl_bin:
                raise Exp005InfraError("指定了 --docker-via-wsl 但未找到 wsl 命令")
            return [wsl_bin, "-d", self.docker_via_wsl, "--", "docker"]
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise Exp005InfraError("未检测到 docker CLI；请在 WSL2 Debian 13 内运行或传入 --docker-via-wsl Debian")
        return [docker_bin]

    def verify_available(self) -> tuple[bool, str]:
        try:
            prefix = self._docker_prefix()
            res = subprocess.run(
                prefix + ["image", "inspect", "--format", "{{.Id}}", self.image_ref],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError, Exp005InfraError) as exc:
            return False, str(exc)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            return False, f"Docker 镜像 {self.image_ref} 不可用: {err[0] if err else res.returncode}"
        got_id = (res.stdout or "").strip()
        if self.expected_image_digest and got_id != self.expected_image_digest:
            return False, f"Docker 镜像摘要不匹配: expected={self.expected_image_digest} got={got_id}"
        return True, f"docker:{self.image_ref} ({got_id})"

    def _run_pytest_container(self, mount_dir: Path, pkg: str, targets: list[str], *, timeout: int = 100) -> tuple[int, str, float]:
        prefix = self._docker_prefix()
        mount_src = to_wsl_path(mount_dir) if self.docker_via_wsl else str(mount_dir.resolve())
        cmd = prefix + [
            "run", "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=512m",
            "--cpus=1",
            "--user=65534:65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=96m",
            "-v", f"{mount_src}:/work:ro",
            self.image_ref,
            "python", "-B", "-c", self._PROBE_SCRIPT, pkg,
            "-p", "no:cacheprovider", "--tb=short", "-v", *targets,
        ]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise Exp005InfraError(f"容器评测执行异常: {type(exc).__name__}: {exc}") from exc
        elapsed_s = round(time.monotonic() - t0, 3)
        text = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode in _DOCKER_INFRA_EXIT_CODES:
            raise Exp005InfraError(f"容器启动或运行时基础设施异常 (exit={proc.returncode}): {text.strip()[:400]}")
        if "AssertionError" in text and "/work/src" in text and "is_relative_to" in text:
            raise Exp005InfraError(f"包导入隔离校验失败: {text.strip()[:400]}")
        return proc.returncode, text, elapsed_s

    def run_public(self, work_dir: Path, public_test_files: list[str], *, timeout: int = 100) -> dict[str, Any]:
        pkg = _detect_src_package(work_dir)
        rc, text, elapsed_s = self._run_pytest_container(work_dir, pkg, sorted(public_test_files), timeout=timeout)
        parsed = parse_pytest_output(text, rc)
        if parsed["tests_run"] == 0 and not parsed["has_collection_error"]:
            raise Exp005InfraError(f"公开测试未执行任何用例 (exit={rc}, ran=0): {text.strip()[:400]}")
        return {
            **parsed,
            "elapsed_s": elapsed_s,
            "tail": text.strip()[-2400:],
        }

    def run_private_grade(
        self,
        work_dir: Path,
        bundle: dict[str, Any],
        stage_num: int,
        *,
        run_upstream_check: bool = True,
        timeout: int = 120,
    ) -> dict[str, Any]:
        """Copy frozen work_dir to a disposable dir, overlay private tests, and grade in isolation."""
        sid = bundle["scenario_id"]
        private_dir: Path = bundle["private_dir"]
        meta: dict[str, Any] = bundle["manifest"]
        expected_public = ["test_public_1.py"] + (["test_public_2.py"] if stage_num == 2 else [])
        expected_hidden = ["test_hidden_1.py"] + (["test_hidden_2.py"] if stage_num == 2 else [])

        with tempfile.TemporaryDirectory(prefix=f"exp005_grade_{sid}_s{stage_num}_") as td:
            grade_dir = Path(td) / "work"
            shutil.copytree(work_dir, grade_dir)
            for hf in expected_hidden:
                shutil.copy2(private_dir / hf, grade_dir / hf)
            if stage_num == 2 and not (grade_dir / "test_public_2.py").is_file():
                shutil.copy2(private_dir / "test_public_2.py", grade_dir / "test_public_2.py")

            pkg = _detect_src_package(grade_dir)
            targets = list(meta["regression"]) + sorted(expected_public + expected_hidden)
            rc, text, elapsed_s = self._run_pytest_container(grade_dir, pkg, targets, timeout=timeout)
            parsed = parse_pytest_output(text, rc)
            if parsed["tests_run"] == 0 and not parsed["has_collection_error"]:
                raise Exp005InfraError(f"{sid} 阶段 {stage_num} 私有评分未运行任何用例 (exit={rc}): {text.strip()[:400]}")

            cases = parsed["cases"]
            upstream_cases = {k: v for k, v in cases.items() if k.startswith("tests/")}
            pub1 = {k: v for k, v in cases.items() if k.startswith("test_public_1.py::")}
            hid1 = {k: v for k, v in cases.items() if k.startswith("test_hidden_1.py::")}
            pub2 = {k: v for k, v in cases.items() if k.startswith("test_public_2.py::")}
            hid2 = {k: v for k, v in cases.items() if k.startswith("test_hidden_2.py::")}

            if not parsed["has_collection_error"]:
                if not upstream_cases:
                    raise Exp005InfraError(f"{sid} 阶段 {stage_num} 缺少上游回归用例结果")
                if len(pub1) != 1 or len(hid1) != 2:
                    raise Exp005InfraError(f"{sid} 阶段 {stage_num} 阶段1探针数异常: pub1={len(pub1)} hid1={len(hid1)}")
                if stage_num == 2 and (len(pub2) != 1 or len(hid2) != 2):
                    raise Exp005InfraError(f"{sid} 阶段 2 探针数异常: pub2={len(pub2)} hid2={len(hid2)}")

            upstream_ok = (
                not parsed["has_collection_error"]
                and bool(upstream_cases)
                and "PASSED" in upstream_cases.values()
                and set(upstream_cases.values()) <= {"PASSED", "SKIPPED", "XFAIL"}
            )
            pub1_ok = bool(pub1) and all(v == "PASSED" for v in pub1.values())
            hid1_ok = bool(hid1) and all(v == "PASSED" for v in hid1.values())
            pub2_ok = bool(pub2) and all(v == "PASSED" for v in pub2.values()) if stage_num == 2 else None
            hid2_ok = bool(hid2) and all(v == "PASSED" for v in hid2.values()) if stage_num == 2 else None

            if stage_num == 1:
                all_passed = (rc == 0) and (not parsed["has_error_status"]) and upstream_ok and pub1_ok and hid1_ok
            else:
                all_passed = (
                    (rc == 0) and (not parsed["has_error_status"])
                    and upstream_ok and pub1_ok and hid1_ok and bool(pub2_ok) and bool(hid2_ok)
                )

            upstream_updated_summary: dict[str, Any] | None = None
            if run_upstream_check and stage_num == 2 and (private_dir / "upstream").is_dir():
                shutil.copytree(private_dir / "upstream", grade_dir, dirs_exist_ok=True)
                up_reg = sorted(
                    f.relative_to(grade_dir).as_posix()
                    for f in (grade_dir / "tests").glob("test_*.py")
                    if f.name != "test_lib.py"
                )
                if sid == "R3-S4" and "tests/test_termui.py" in up_reg:
                    up_reg.remove("tests/test_termui.py")
                    up_reg.append("tests/test_termui.py::test_tempfile_pager_handles_ansi")
                up_targets = up_reg + sorted(expected_public + expected_hidden)
                u_rc, u_text, u_elapsed = self._run_pytest_container(grade_dir, pkg, up_targets, timeout=timeout)
                u_parsed = parse_pytest_output(u_text, u_rc)
                u_cases = u_parsed["cases"]
                u_up = {k: v for k, v in u_cases.items() if k.startswith("tests/")}
                u_ok = (
                    u_rc == 0
                    and not u_parsed["has_collection_error"]
                    and not u_parsed["has_error_status"]
                    and bool(u_up)
                    and "PASSED" in u_up.values()
                    and set(u_up.values()) <= {"PASSED", "SKIPPED", "XFAIL"}
                )
                upstream_updated_summary = {
                    "ok": u_ok,
                    "returncode": u_rc,
                    "tests_run": u_parsed["tests_run"],
                    "failed_cases": sorted(k for k, v in u_cases.items() if v in ("FAILED", "ERROR")),
                    "elapsed_s": u_elapsed,
                }

            return {
                "stage": stage_num,
                "all_passed": all_passed,
                "returncode": rc,
                "code_load_error": parsed["has_collection_error"],
                "upstream_regression_passed": upstream_ok,
                "stage1_public_passed": pub1_ok,
                "stage1_hidden_passed": hid1_ok,
                "stage2_public_passed": pub2_ok,
                "stage2_hidden_passed": hid2_ok,
                "tests_run": parsed["tests_run"],
                "upstream_counts": dict(Counter(upstream_cases.values())),
                "failed_cases": sorted(k for k, v in cases.items() if v in ("FAILED", "ERROR")),
                "custom_cases": {k: v for k, v in sorted(cases.items()) if not k.startswith("tests/")},
                "elapsed_s": elapsed_s,
                "tail": "" if all_passed else text.strip()[-2000:],
                "upstream_updated_check": upstream_updated_summary,
            }


