"""Shared experiment infrastructure: endpoints, pricing, cost tracking, checkpoints, sandbox, and stats."""

from experiments.common.checkpoint import (
    ENGINE_COMPAT_KEYS,
    ResumeMismatchError,
    atomic_write_json,
    build_run_meta,
    check_resume_engine_compat,
    engine_compat_fingerprint,
    git_head_sha,
    guard_checkpoint_path,
    resolve_resume_provenance,
    runner_script_sha256,
    sha256_file,
    sha256_text,
    update_checkpoint_section,
    utc_now,
)
from experiments.common.config import DATA, LIVE_DB, configure_engine, local_run, saved_config, selected
from experiments.common.cost_tracker import (
    BudgetExceededError,
    CostTracker,
    chat_resilient,
    chat_resilient_with_events,
    estimate_messages_max_prompt_tokens,
)
from experiments.common.endpoints import load_saved_config, resolve_experiment_endpoints
from experiments.common.pricing import build_pricing_fingerprint, load_pricing
from experiments.common.sandbox import (
    SandboxExecutionError,
    SandboxUnavailableError,
    build_sanitized_subprocess_env,
    check_sandbox_available,
    to_wsl_path,
)
from experiments.common.stats import exact_paired_binomial_p
from experiments.common.telemetry_hw import (
    probe_local_engine_metadata,
    safe_sample_gpu_telemetry,
    sample_gpu_telemetry,
)

__all__ = [
    "BudgetExceededError",
    "CostTracker",
    "DATA",
    "ENGINE_COMPAT_KEYS",
    "LIVE_DB",
    "ResumeMismatchError",
    "SandboxExecutionError",
    "SandboxUnavailableError",
    "atomic_write_json",
    "build_pricing_fingerprint",
    "build_run_meta",
    "build_sanitized_subprocess_env",
    "chat_resilient",
    "chat_resilient_with_events",
    "check_resume_engine_compat",
    "check_sandbox_available",
    "configure_engine",
    "engine_compat_fingerprint",
    "estimate_messages_max_prompt_tokens",
    "exact_paired_binomial_p",
    "git_head_sha",
    "guard_checkpoint_path",
    "load_pricing",
    "load_saved_config",
    "local_run",
    "probe_local_engine_metadata",
    "resolve_experiment_endpoints",
    "resolve_resume_provenance",
    "runner_script_sha256",
    "safe_sample_gpu_telemetry",
    "sample_gpu_telemetry",
    "saved_config",
    "selected",
    "sha256_file",
    "sha256_text",
    "to_wsl_path",
    "update_checkpoint_section",
    "utc_now",
]
