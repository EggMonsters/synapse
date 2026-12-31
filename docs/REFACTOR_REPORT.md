# Synapse Architecture Refactoring Report / 全项目架构重构报告

- The original review candidate was `ai/gemini-refactor` at `01fcf9c`, based on `main` at `5e5109a`.
- **Date**: 2026-12-31
- **Scope**: Structural reorganization, technical-debt cleanup, experiment isolation, test organization, and documentation alignment. Zero new business features (no EXP-006 logic added); zero paid or live model API calls executed.

---

## Integration review

The first Windows review run had two errors in 328 tests. Both worktree tests passed in isolation. Restoring the entire process environment after other tests had removed empty Git configuration values. The tests now patch a copy of the environment. The original suite also missed a broken token estimator import in `--local-stress`.

| Review change | Verification |
| --- | --- |
| `371532c` uses the same breaker implementation with separate state for the judge and each worker key. It also isolates test settings. | Three consecutive failures trigger a 60-second cooldown. Tests cover per-key isolation, reset on success and expiry. Both Windows worktree tests passed in the full run. |
| `91da8f6` restores the HTTP(S) loopback guard and updates the benchmark for the new context and execution modules. | Six tasks completed against a simulated endpoint with five generation requests. The test checks the selected source, 16K window adjustment, dependency order and cached repeat. |
| `a322466` restores EXP-003 pricing validation and the EXP-005 all-tie result. | Tested the original rate ceiling, source text and number types. The paired test returns `1.0` when there are no discordant pairs. All 325 nonnegative win/loss combinations with up to 24 discordant pairs matched the baseline. |

**Reviewed code at `a322466`** — `python -m unittest discover -s tests -t . -v` passed **333/333** tests in 29.54 seconds on Windows with Python 3.12.1. All 314 baseline test methods remain present. Sections 1–7 describe the original candidate, with corrected measurements.

- `python -m synapse_core.verification.code_health` counted 383 Python files, 49,918 code lines, mean complexity 5.26, maximum complexity 103, 66 duplicate groups and no module import cycles. An independent AST scan found no imports from core into experiments or from EXP-005 into EXP-004.
- A temporary loopback server served all 10 web assets. The checks covered state, ETag 304, cross-origin rejection, providers, performance, plans, analytics, Alpha, research and the CLI submission, verification and stop commands. All eight experiment entry points accepted `--help`.
- Two independent copies of the same read-only SQLite snapshot passed integrity checks and preserved all 47 task rows. The old and new engines returned identical state, plans, buffer status and events. Only `generated_at` differed in analytics.
- EXP-004 passed 20/20 packages and 22/22 fingerprint probes. Across the R, K, C, DS and J dry runs, only time measurements and version metadata differed from the baseline.
- EXP-005 validated 12 packages and 120 stored Docker receipts. All 24 dry-run pairs (12 cloud and 12 local) matched the baseline after excluding time measurements, version metadata and temporary worker IDs. These checks evaluated report compatibility without live inference or container execution.

---

## 1. Executive Summary

This refactor transformed Synapse from a flat 30-file root directory (with a 3,380-line EXP-004 runner, a 2,326-line `alpha_research.py`, a 2,323-line `telemetry.py`, a 2,116-line `engine.py`, a circular import between `cache_manager` and `models`, and 17 cross-imports from EXP-005 into EXP-004 internals) into a clean, layered, zero-cycle package architecture:

- **`synapse.py`** remains the sole root Python entry script (thin 65-line launcher preserving 100% of existing CLI/server startup flags and `start-synapse.cmd` behavior).
- **`synapse_core/`** cleanly separates 13 production domains (`common`, `core`, `storage`, `providers`, `context`, `cache`, `scheduling`, `solver`, `execution`, `verification`, `telemetry`, `cli`, `web`) with **0** circular imports and **0** reverse imports into `experiments/`.
- **`experiments/`** isolates `common/` infrastructure (`config`, `pricing`, `cost_tracker`, `checkpoint`, `endpoints`, `sandbox`, `telemetry_hw`, `stats`) and all EXP-001..005 / benchmark runners with **0** cross-experiment coupling between EXP-005 and EXP-004.
- **`tests/`** is organized into `unit/`, `integration/`, `regression/`, and `experiments/` with **328 / 328** tests passing (up from 314 baseline with 14 new characterization and utility tests; 0 tests deleted or weakened).

---

## 2. Quantitative Before / After Comparison

> Section 2.1 compares tracked Python files at `5e5109a` and the original refactor candidate. The integration review repeated the code-health scan on clean Git archives. The original one-off `audit_metrics.py` script is outside the repository. Its tokenizer counts lines spanned by multiline strings, including blank and comment-like lines. The repository's `code_health.py` skips blank lines and lines starting with `#` after indentation. Each row below uses one consistent counting method across both revisions.

### 2.1 Tool-Measured Metrics

| Metric | Measurement Tool | Before (`main @ 5e5109a`) | After (`ai/gemini-refactor`) | Delta |
| :--- | :--- | :---: | :---: | :---: |
| **Root `.py` files** | Directory scan | 30 | **1** (`synapse.py`) | **−29 (−96.7%)** |
| **Total tracked `.py` files (incl. 252 frozen `benchmarks/`)** | `audit_metrics.py` / `code_health.py` | 307 | 382 *(+75 modular files & `__init__.py`)* | +75 |
| **Non-benchmark `.py` files (Core + Exp + Tests)** | `audit_metrics.py` | 55 (20 core / 10 exp / 25 tests) | 130 (70 core / 29 exp / 31 tests) | +75 |
| **Total effective LOC (all tracked `.py`)** | `code_health.py` | 47,385 | 49,827 | +5.2% *(exports, types, facades)* |
| **Core / experiments (excluding tests and frozen benchmarks)** | `code_health.py` | 17,704 (**62.6%**) / 10,597 (**37.4%**) | 19,166 (**63.2%**) / 11,180 (**36.8%**) | Core +0.6 percentage points |
| **Core / experiments (token-bearing lines)** | Python `tokenize` | 17,743 (**62.2%**) / 10,773 (**37.8%**) | 19,199 (**62.8%**) / 11,353 (**37.2%**) | Core +0.6 percentage points |
| **Max single file lines (entire repo)** | `audit_metrics.py` | 3,380 (`exp004_runner.py`) | **1,922** (`synapse_core/verification/gates.py`) | **−43.1%** |
| **Max single file lines (core)** | `audit_metrics.py` | 2,326 (`alpha_research.py`) | **1,922** (`synapse_core/verification/gates.py`) | **−17.4%** |
| **Physical lines in the engine coordinator** | `code_health.py` | 2,116 (`engine.py`) | **386** (`synapse_core/core/engine.py`) | **−81.8%** |
| **Max single file lines (experiments)** | `audit_metrics.py` | 3,380 (`exp004_runner.py`) | **1,421** (`experiments/benchmarks/pilot_level1.py`) | **−58.0%** |
| **Max function length (entire repo)** | `code_health.py` | 718L (`telemetry.py::_compute_analytics_from_dataset`) | **528L** (`experiments/benchmarks/pilot_level1.py::run_pilot`) | **−26.5%** |
| **Max function length (core)** | `code_health.py` | 718L (`telemetry.py::_compute_analytics_from_dataset`) | **291L** (`synapse_core/verification/code_health.py::analyze_project`) | **−59.5%** |
| **Max cyclomatic complexity (entire repo)** | `code_health.py` / `audit_metrics.py` | 281 / 294 (`telemetry.py::_compute_analytics_from_dataset`) | **103** / **114** (`experiments/exp004/pilot_c_ds.py::run_pilot_c`) | **−63.3% / −61.2%** |
| **Max cyclomatic complexity (core)** | `code_health.py` | 281 (`telemetry.py::_compute_analytics_from_dataset`) | **79** (`synapse_core/telemetry/alpha_research.py::import_zip_bytes`) | **−71.9%** |
| **Average cyclomatic complexity (entire repo)** | `code_health.py` | 5.69 | **5.28** | **−7.2%** |
| **Circular import cycles** | `code_health.py` & `audit_metrics.py` | 1 (`cache_manager <-> models`) | **0** | **−100%** |
| **Core → Experiments reverse imports** | AST import scan | 0 | **0** | Maintained |
| **EXP-005 → EXP-004 direct symbol imports** | AST import scan | 17 (incl. 6 private `_*`) | **0** | **−100%** |
| **Duplicate function groups (all repo, incl. 60 in `benchmarks/`)** | `code_health.py` | 73 | **66** | **−7** |
| **Duplicate function groups (non-benchmark)** | `code_health.py` | 13 | **6** *(4 in tests, 2 intentional 3–4L parallel wrappers; 0 cross-file prod dups)* | **−53.8%** |
| **Cross-package private accesses (non-test)** | AST scan | 33 | **0** *(17 remaining are strictly intra-subpackage helpers)* | **−100%** |
| **Blocking code-health debt items** | `code_health.py` | 85 | **79** | **−6 (−7.1%)** |
| **Bare `except:` blocks** | `audit_metrics.py` | 0 | **0** | Maintained |
| **Unit / integration / regression / experiment tests** | `unittest discover` | 314 / 314 (100%) | **328 / 328 (100%)** | **+14 tests, 0 regressions** |

### 2.2 Manual Architectural Judgments

- **Package layout choice (`synapse_core/` vs `src/synapse/`)**: Placing the package at `synapse_core/` preserves Synapse's zero-setup contract (`python synapse.py ...` and `python -m unittest discover -s tests -t .` work out of the box on Windows, Linux, and WSL without `pip install -e .` or `PYTHONPATH=src`), while completely avoiding name collision with root `synapse.py`.
- **Preserved historical experiment protocol fidelity**: EXP-001 through EXP-005 prompt wordings, scaffold stubs, scoring rules, Latin-square schedules, budget formulas, and checkpoint schemas were intentionally kept intact rather than over-abstracted, ensuring full reproducibility and traceability of published reports.
- **Honest boundaries over premature wiring**: Standalone libraries (`security.py`, `backup.py`, `code_health.py`) were placed into their canonical domain packages (`verification/`, `storage/`) rather than forced into `Engine.execute()` without explicit product requirements; inaccurate documentation claiming `Engine --> security_gateway` was corrected.

---

## 3. Directory Structure: Before vs After

### Before (`main @ 5e5109a`)

```text
synapse/
├── alpha_research.py, backup_manager.py, cache_manager.py, client.py, code_health.py,
├── compare.py, context_assembler.py, engine.py, exp004_runner.py, exp005_policy.py,
├── exp005_preflight.py, exp005_runner.py, experiment_config.py,
├── experiment_exp003_ablation.py, experiment_exp003_deepseek.py,
├── experiments_exp001_exp002.py, lab.py, models.py, perf_monitor.py,
├── pilot_level1.py, planner.py, project_memory.py, providers.py, quality_gates.py,
├── scheduler.py, security_gateway.py, solver.py, synapse.py, telemetry.py, workspace_iso.py
├── benchmarks/
├── docs/
├── skills/
├── tests/   (24 flat test_*.py files + BOM-encoded __init__.py)
└── web/
```

### After (`ai/gemini-refactor`)

```text
synapse/
├── synapse.py                 # Single root entry point (CLI + loopback server)
├── pyproject.toml
├── synapse_core/
│   ├── common/                # time_utils, json_utils, net, paths, text, sqlite_utils
│   ├── core/                  # engine, lifecycle, service
│   ├── storage/               # database, task_repository, backup
│   ├── providers/             # http, usage, discovery, adapter, config
│   ├── context/               # assembler, budget, memory, prompt_builder
│   ├── cache/                 # prefix, fingerprint, decision_cache, artifact_cache, affinity
│   ├── scheduling/            # rules, judge, circuit_breaker, scheduler, worker_pool
│   ├── solver/                # strategies, errors, store, progress, decompose, escalation, planner
│   ├── execution/             # executor, worktree
│   ├── verification/          # service, gates, lab, security, code_health
│   ├── telemetry/             # telemetry_core, analytics_domains, perf_monitor, alpha_scrub, alpha_export, alpha_research
│   ├── cli/                   # client
│   └── web/                   # lock, routes, server
├── experiments/
│   ├── common/                # config, pricing, cost_tracker, checkpoint, endpoints, sandbox, telemetry_hw, stats
│   ├── benchmarks/            # compare, pilot_level1
│   ├── exp001_002/            # runner
│   ├── exp003/                # ablation, deepseek
│   ├── exp004/                # gate0, pilots_krj, pilot_c_ds, runner
│   └── exp005/                # policy, preflight, context_patch, sandbox, runner
├── benchmarks/                # Untouched frozen packages & schedules
├── docs/                      # Added REFACTOR_AUDIT.md, ARCHITECTURE.md, REFACTOR_REPORT.md
├── skills/
├── tests/
│   ├── unit/                  # 15 unit test modules
│   ├── integration/           # 3 integration test modules
│   ├── regression/            # 2 regression & baseline characterization test modules
│   └── experiments/           # 6 EXP-003/004/005 test modules
└── web/
```

---

## 4. Deleted / Retired Files and Reasons

All **29** deleted files were flat root modules whose implementations were migrated, split by responsibility, and verified under `synapse_core/` or `experiments/` (no historical logs, benchmarks, configs, keys, or data were deleted):

| Retired Root File | Replacement Canonical Path(s) | Reason |
| :--- | :--- | :--- |
| `alpha_research.py` | `synapse_core/telemetry/{alpha_scrub,alpha_export,alpha_research}.py` | Split 2,326L monolith into scrubbing/export/research modules |
| `backup_manager.py` | `synapse_core/storage/backup.py` | Consolidated into `storage` domain |
| `cache_manager.py` | `synapse_core/cache/{prefix,fingerprint,decision_cache,artifact_cache,affinity}.py` | Separated distinct cache layers & resolved `cache_manager <-> models` cycle |
| `client.py` | `synapse_core/cli/client.py` | Consolidated into `cli` package |
| `code_health.py` | `synapse_core/verification/code_health.py` | Consolidated into `verification` domain (removed unused `sys` import) |
| `context_assembler.py` | `synapse_core/context/{assembler,budget}.py` | Separated AST slicing from context-window budget fitting |
| `engine.py` | `synapse_core/core/{engine,lifecycle,service}.py`, `execution/executor.py`, `storage/{database,task_repository}.py`, `scheduling/worker_pool.py`, `verification/service.py` | Decomposed 2,116L monolith into cohesive services & slim coordinator |
| `lab.py` | `synapse_core/verification/lab.py` | Consolidated into `verification` domain |
| `models.py` | `synapse_core/providers/{http,usage,discovery,adapter}.py`, `scheduling/{rules,judge}.py`, `context/prompt_builder.py` | Separated transport, usage parsing, prompt building, rules, and judge; removed dead `last_decision_margin` |
| `perf_monitor.py` | `synapse_core/telemetry/perf_monitor.py` | Consolidated into `telemetry` domain |
| `planner.py` | `synapse_core/solver/planner.py` | Consolidated into `solver` domain; decomposed 410L `_validate_and_normalize_blueprint` |
| `project_memory.py` | `synapse_core/context/memory.py` | Consolidated into `context` domain |
| `providers.py` | `synapse_core/providers/config.py` | Consolidated into `providers` domain; decomposed `change()` |
| `quality_gates.py` | `synapse_core/verification/gates.py` | Consolidated into `verification` domain; removed unused `datetime`/`timezone` imports |
| `scheduler.py` | `synapse_core/scheduling/{scheduler,circuit_breaker}.py` | Extracted `CircuitBreaker` & separated scheduling concerns |
| `security_gateway.py` | `synapse_core/verification/security.py` | Consolidated into `verification` domain |
| `solver.py` | `synapse_core/solver/{strategies,errors,store,progress,decompose,escalation}.py` | Separated strategies, error taxonomy, persistence, Loop Guard, decomposition & escalations |
| `telemetry.py` | `synapse_core/telemetry/{telemetry_core,analytics_domains}.py` | Split 718L/CC=294 analytics monolith into 8 domain functions + decomposed dataset loader |
| `workspace_iso.py` | `synapse_core/execution/worktree.py` | Consolidated into `execution` domain; exposed public `run_git` |
| `experiment_config.py` | `experiments/common/config.py` | Isolated into shared experiment infrastructure |
| `compare.py` | `experiments/benchmarks/compare.py` | Isolated benchmark harness; deduplicated loopback check & exposed public `auto_baseline_effort` |
| `pilot_level1.py` | `experiments/benchmarks/pilot_level1.py` | Isolated benchmark pilot; deduplicated `_run_git`/`utc_now` & removed unused imports |
| `experiments_exp001_exp002.py` | `experiments/exp001_002/runner.py` | Isolated EXP-001/002; removed private cross-calls & unused `providers` import |
| `experiment_exp003_ablation.py` | `experiments/exp003/ablation.py` | Isolated EXP-003 ablation; removed unused `math`/`solver` imports |
| `experiment_exp003_deepseek.py` | `experiments/exp003/deepseek.py` | Isolated EXP-003-DS and shared field validation via `experiments.common.pricing` |
| `exp004_runner.py` | `experiments/exp004/{gate0,pilots_krj,pilot_c_ds,runner}.py` + `experiments/common/*` | Split 3,380L monolith & extracted shared cost/checkpoint/sandbox/GPU infra |
| `exp005_policy.py` | `experiments/exp005/policy.py` | Isolated frozen EXP-005 policy |
| `exp005_preflight.py` | `experiments/exp005/preflight.py` | Isolated EXP-005 preflight verifier |
| `exp005_runner.py` | `experiments/exp005/{context_patch,sandbox,runner}.py` + `experiments/common/*` | Split 2,226L runner & eliminated all 17 direct imports from EXP-004 |

Additional verified dead code cleaned in place:
- Dead module global `last_decision_margin` (previously set only by legacy `models.py` and never read in production).
- UTF-8 BOM (`U+FEFF`) stripped from `tests/__init__.py`.
- Verified unused imports removed across core, experiments, and tests (`sys` in `code_health`, `datetime`/`timezone` in `gates`, `defaultdict` in `telemetry_core`, `now` in `alpha_scrub`, `_hash_project` in `alpha_research`, `models`/`sys`/`solver` in `pilot_level1`, `providers` in `exp001_002`, `math`/`solver` in `exp003/ablation`, `math` in `exp003/deepseek`, `checkpoint_mod` in `exp004/gate0`, `_to_wsl_path`/`_normalize_rel_posix` in `exp005/runner`, `cache_manager`/`sqlite3` in `test_exp003_improvements`, `subprocess`/`contextlib` in `test_exp005_runner`).

---

## 5. Retained Technical Debt (Recommended for Follow-Up)

| Priority | Location | Observation & Recommended Next Step |
| :---: | :--- | :--- |
| **P1** | `synapse_core/verification/gates.py` (1,922L) | Largest remaining single file; combines L1–L5 gate runners, test-command preflight, recovery manager, and architecture invalidation analyzer. Consider splitting into `gates_l1_l5.py`, `preflight.py`, `recovery.py`, and `invalidation.py` in a dedicated PR. |
| **P2** | `synapse_core/telemetry/alpha_research.py::import_zip_bytes` (252L, CC=79) & `telemetry_core.py::generate_recommendations` (220L, CC=72) | Top two remaining core functions by cyclomatic complexity; both are well-tested and straightforward to extract into validation/rule helpers. |
| **P2** | `synapse_core/verification/security.py`, `storage/backup.py`, `verification/code_health.py` | Complete, tested libraries not yet wired into HTTP routes or `Engine` runtime hooks. Decide whether to expose them via CLI/Web endpoints or keep as opt-in utility libraries. |
| **P2** | `web/app.js` | Frontend console JS was outside this Python architecture refactor scope and remains a large single file; consider modularizing alongside UI work. |
| **P3** | `experiments/exp004/*` (`run_pilot_c` CC=103, `run_pilot_r` CC=100) & `experiments/exp005/runner.py` (`run_exp005` CC=99) | Kept structurally close to audited historical experiment scripts to preserve checkpoint/resume invariants; avoid altering unless revisiting EXP-004/005 protocols. |
| **P3** | `experiments/exp004/` & `synapse_core/telemetry/alpha_*` intra-package private imports (17 edges) | All 17 remaining private imports are strictly intra-subpackage; can optionally be promoted to package-public helpers (`compute_problem_digest`, `scrub_string`, etc.). |

---

## 6. Verification Matrix & Unverified Items

### 6.1 Verified Checks (All Passed)

| Check | Command / Scope | Result |
| :--- | :--- | :--- |
| **Full test suite** | `python -m unittest discover -s tests -t .` | **PASS — 328 / 328 tests in 28.75s** |
| **CLI startup & command compatibility** | `synapse.py --help`, `status --help`, `submit --help`; live ephemeral loopback server + `status --brief`, `submit`, `show 1`, `analytics` | **PASS** (exit 0 on all commands, task created & fetched cleanly) |
| **Web server & HTTP API compatibility** | Ephemeral loopback server: `GET /api/state` (200 + ETag **304**), `GET /api/providers` (200), `GET /api/perf?sample=0` (200), same-origin `POST` guard (403) | **PASS** |
| **Original SQLite DB copy read & migration** | Read-only SQLite backup copy of `.synapse/tasks.sqlite3` into temp dir → `Engine(tmp_db)` → `state()`, `analytics()`, `buffer_status()`, `PRAGMA integrity_check` | **PASS** (`integrity_check=ok`, 47/47 tasks preserved, original DB untouched) |
| **Legacy V1 DB schema migration** | `tests/regression/test_refactor_baseline.py` & `tests/integration/test_v2_integration.py` | **PASS** |
| **Worker selection, scheduling & circuit breaker** | `tests/unit/test_scheduler.py`, `tests/integration/test_pool.py`, `tests/regression/test_refactor_baseline.py` | **PASS** |
| **Cache hit & post-edit disk invalidation** | `tests/unit/test_cache.py`, `tests/experiments/test_exp003_improvements.py`, `tests/regression/test_refactor_baseline.py`, EXP-004-R offline (22/22 probes) | **PASS** |
| **Concurrent file conflict & DAG gating** | `tests/integration/test_pool.py`, `tests/regression/test_refactor_baseline.py` | **PASS** |
| **Solver retry, Loop Guard & escalation** | `tests/unit/test_solver.py`, `tests/integration/test_v2_integration.py` | **PASS** |
| **Model adapter request/response & DeepSeek usage** | `tests/unit/test_providers.py`, `tests/regression/test_portability.py`, `tests/regression/test_refactor_baseline.py` | **PASS** |
| **EXP-004 Gate 0** | `python -m experiments.exp004.runner --gate0` & `python experiments/exp004/runner.py --help` | **PASS — 20/20 problems, 22/22 offline R probes** |
| **EXP-005 offline preflight** | `python -m experiments.exp005.preflight --root <private-exp005-dir>` | **PASS — 12/12 packages, 120/120 Docker receipts verified** |
| **EXP-005 offline dry-run** | `python -m experiments.exp005.runner --layer cloud --pairs 4,5 --exp005-root ... --out <tmp>` | **PASS — 2/2 pairs completed offline (`dry_run=true`)** |
| **Static hygiene & whitespace** | `git diff --check`, AST cycle check (`cycles=0`), reverse-dep check (`0`) | **PASS** |
| **Main worktree isolation** | `git -C <main-worktree> status --short` | **PASS — clean on `main @ 5e5109a` during the original audit** |

### 6.2 Explicitly Unverified Items (By Policy / Environment Scope)

- **Live paid cloud API calls & live local GPU/Jev inference runs**: Intentionally NOT executed per task constraints (zero paid API calls, no real model experiment runs).
- **Live Docker container execution in EXP-004 / EXP-005**: Not executed live; verified offline via mocked container harnesses (`test_exp004_harness`, `test_exp004_recovery`, `test_exp005_runner`) and offline receipt validation (`exp005.preflight`).
- **Linux / macOS / WSL runtime execution**: This environment is Windows 11 + Python 3.12.1; POSIX path, env-key (`SYNAPSE_KEY_*`), and graceful hardware-telemetry degradation branches were verified via unit tests (`test_portability.py`, `test_perf_monitor.py`, `test_alpha_research.py`), not executed natively on a Linux/macOS host.

---

## 7. Git Branch & Commit History

- **Branch**: `ai/gemini-refactor` (base: `main @ 5e5109a`)
- The table records the ten local commits as submitted for review, before integration.

| # | Commit SHA | Summary |
| :-: | :--- | :--- |
| 1 | `4d94bca` | `docs: audit architecture and technical debt` |
| 2 | `74a5659` | `test: capture existing behavior before refactoring` |
| 3 | `4fb7148` | `refactor: consolidate shared utilities` |
| 4 | `8459757` | `refactor: isolate model providers and adapters` |
| 5 | `fe08591` | `refactor: separate scheduling and execution` |
| 6 | `c364e31` | `refactor: extract storage and task lifecycle` |
| 7 | `36e2221` | `refactor: isolate experiment infrastructure` |
| 8 | `57069f0` | `chore: remove verified dead code` |
| 9 | `55b81e6` | `docs: update architecture and contributor guides` |
| 10 | `01fcf9c` | `chore: fix trailing whitespace and eof newlines` |
