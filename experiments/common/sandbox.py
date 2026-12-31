"""Shared Docker sandbox probes, sanitized subprocess environments, and WSL path helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


class SandboxUnavailableError(RuntimeError):
    """Raised when isolated execution is required for model code but no sandbox is available."""


class SandboxExecutionError(SandboxUnavailableError):
    """Raised when the container sandbox fails to launch or invoke the test runner."""


def build_sanitized_subprocess_env(exec_tmp: Path) -> dict[str, str]:
    """Construct a minimal allowlist-only env for test subprocesses (never inherits host secrets)."""
    exec_tmp.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "PATH": str(Path(sys.executable).parent),
        "TEMP": str(exec_tmp),
        "TMP": str(exec_tmp),
        "TMPDIR": str(exec_tmp),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "NO_PROXY": "*",
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR", "OS"):
            val = os.environ.get(key)
            if val:
                env[key] = val
    else:
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
    return env


def check_sandbox_available(
    docker_image: str = "python:3.12-slim",
    *,
    which_fn=None,
    run_fn=None,
) -> tuple[bool, str]:
    """Verify whether a Docker container sandbox is reachable for isolating model-generated code."""
    docker_bin = (which_fn or shutil.which)("docker")
    if not docker_bin:
        return False, "docker CLI 未安装或不在 PATH 中"
    try:
        info = (run_fn or subprocess.run)(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError as exc:
        return False, f"docker 探测失败: {exc}"
    if info.returncode != 0:
        err = (info.stderr or info.stdout or "").strip().splitlines()
        return False, f"docker daemon 不可用: {err[0] if err else info.returncode}"
    return True, f"docker:{info.stdout.strip()} image={docker_image}"


def to_wsl_path(path: Path) -> str:
    """Convert a Windows drive path to ``/mnt/<drive>/...`` for WSL Docker mounts."""
    resolved = path.resolve()
    raw = str(resolved)
    if os.name != "nt":
        return raw
    if len(raw) >= 2 and raw[1] == ":":
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}"
    return raw.replace("\\", "/")
