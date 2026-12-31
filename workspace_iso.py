"""Compatibility facade delegating to ``synapse_core.execution.worktree``."""

from synapse_core.execution.worktree import (
    _run_git,
    branch_name,
    changed_files,
    check_write_contract,
    cleanup_worktree,
    commit_worktree,
    create_worktree,
    is_git_repo,
    merge_worktree,
    run_git,
    run_tests,
    worktree_path,
)

__all__ = [
    "_run_git",
    "branch_name",
    "changed_files",
    "check_write_contract",
    "cleanup_worktree",
    "commit_worktree",
    "create_worktree",
    "is_git_repo",
    "merge_worktree",
    "run_git",
    "run_tests",
    "worktree_path",
]
