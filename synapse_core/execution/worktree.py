"""Lightweight Git Worktree isolation manager for parallel worker edits and verification."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


def run_git(cwd: str | Path, args: list[str], timeout: float = 30) -> subprocess.CompletedProcess[str]:
    """Run a ``git`` subcommand with ``shell=False`` and UTF-8 decoding."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


_run_git = run_git


def is_git_repo(repo_dir: str | Path) -> bool:
    """Return True if ``repo_dir`` is inside a Git working tree."""
    try:
        res = run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"], timeout=10)
        return res.returncode == 0 and res.stdout.strip().lower() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def worktree_path(repo_dir: str | Path, task_id: int, root_dir: str | Path | None = None) -> Path:
    base = Path(root_dir) if root_dir else (Path(repo_dir) / ".synapse" / "worktrees")
    return base / f"task-{int(task_id)}"


def branch_name(task_id: int) -> str:
    return f"synapse/task-{int(task_id)}"


def create_worktree(
    repo_dir: str | Path,
    task_id: int,
    base_ref: str = "HEAD",
    root_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Create an isolated git worktree & branch for a task."""
    repo = Path(repo_dir).resolve()
    if not is_git_repo(repo):
        raise ValueError(f"{repo} 不是 Git 仓库，无法创建隔离 worktree")
    wt = worktree_path(repo, task_id, root_dir=root_dir)
    branch = branch_name(task_id)
    if wt.exists():
        cleanup_worktree(repo, task_id, root_dir=root_dir, delete_branch=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    res = run_git(repo, ["worktree", "add", "-b", branch, str(wt), base_ref])
    if res.returncode != 0:
        raise RuntimeError(f"创建 worktree 失败：{res.stderr.strip() or res.stdout.strip()}")
    return {"task_id": int(task_id), "path": str(wt), "branch": branch}


def changed_files(wt_path: str | Path) -> list[str]:
    """Return sorted relative file paths modified/added/deleted inside a worktree."""
    res = run_git(wt_path, ["status", "--porcelain"])
    if res.returncode != 0:
        raise RuntimeError(f"读取 worktree 状态失败：{res.stderr.strip()}")
    files = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        files.append(entry.replace("\\", "/"))
    return sorted(set(files))


def check_write_contract(wt_path: str | Path, allowed_write_files: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Ensure all modified files inside the worktree stay within the declared write_files contract."""
    actual = changed_files(wt_path)
    if not allowed_write_files:
        return {"ok": True, "changed": actual, "violations": []}
    allowed = {Path(p).as_posix().lstrip("./") for p in allowed_write_files if p}
    violations = [f for f in actual if f.lstrip("./") not in allowed]
    return {"ok": not violations, "changed": actual, "violations": violations}


def run_tests(wt_path: str | Path, test_command: str | list[str] | tuple[str, ...], timeout: float = 120) -> dict[str, Any]:
    """Execute a verification command inside the isolated worktree (``shell=False``)."""
    if isinstance(test_command, str):
        argv = shlex.split(test_command, posix=False)
        argv = [a.strip('"').strip("'") for a in argv]
    else:
        argv = [str(a) for a in test_command]
    if not argv:
        raise ValueError("test_command 不能为空")
    start = time.monotonic()
    try:
        res = subprocess.run(
            argv,
            cwd=str(wt_path),
            shell=False,
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("SYNAPSE_KEY_")},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "ok": res.returncode == 0,
            "exit_code": res.returncode,
            "timed_out": False,
            "ms": round((time.monotonic() - start) * 1000),
            "stdout": res.stdout or "",
            "stderr": res.stderr or "",
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "exit_code": None,
            "timed_out": True,
            "ms": round((time.monotonic() - start) * 1000),
            "stdout": (exc.stdout or b"").decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or ""),
            "stderr": (exc.stderr or b"").decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or ""),
        }


def commit_worktree(wt_path: str | Path, message: str) -> bool:
    """Stage and commit changes inside the isolated worktree branch."""
    if not changed_files(wt_path):
        return False
    add = run_git(wt_path, ["add", "-A"])
    if add.returncode != 0:
        raise RuntimeError(f"git add 失败：{add.stderr.strip()}")
    commit = run_git(
        wt_path,
        ["-c", "user.name=Synapse", "-c", "user.email=synapse@local", "commit", "-m", message],
    )
    if commit.returncode != 0:
        raise RuntimeError(f"git commit 失败：{commit.stderr.strip() or commit.stdout.strip()}")
    return True


def merge_worktree(
    repo_dir: str | Path,
    task_id: int,
    root_dir: str | Path | None = None,
    commit_message: str | None = None,
) -> dict[str, Any]:
    """Commit worktree changes if needed, merge into main repo branch cleanly, or abort on conflict."""
    repo = Path(repo_dir).resolve()
    wt = worktree_path(repo, task_id, root_dir=root_dir)
    branch = branch_name(task_id)
    if not wt.exists():
        raise ValueError(f"worktree 不存在：{wt}")
    if changed_files(wt):
        commit_worktree(wt, commit_message or f"synapse: task #{int(task_id)}")
    merge = run_git(repo, ["merge", "--no-ff", branch, "-m", commit_message or f"Merge {branch}"])
    if merge.returncode != 0:
        run_git(repo, ["merge", "--abort"])
        raise RuntimeError(f"合并分支 {branch} 冲突，已安全回滚：{merge.stderr.strip() or merge.stdout.strip()}")
    return {"ok": True, "branch": branch, "merged": True}


def cleanup_worktree(
    repo_dir: str | Path,
    task_id: int,
    root_dir: str | Path | None = None,
    delete_branch: bool = True,
) -> dict[str, Any]:
    """Remove worktree directory and optionally delete its temporary branch."""
    repo = Path(repo_dir).resolve()
    wt = worktree_path(repo, task_id, root_dir=root_dir)
    branch = branch_name(task_id)
    if wt.exists():
        res = run_git(repo, ["worktree", "remove", "--force", str(wt)])
        if res.returncode != 0 and wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
            run_git(repo, ["worktree", "prune"])
    else:
        run_git(repo, ["worktree", "prune"])
    if delete_branch:
        run_git(repo, ["branch", "-D", branch])
    return {"ok": True, "removed": str(wt), "branch": branch}
