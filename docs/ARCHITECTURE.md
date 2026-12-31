# Synapse Architecture Guide / Synapse 架构指南

> **Scope**: Authoritative architecture reference for the refactored Synapse codebase (`synapse.py` + `synapse_core/` + `experiments/`).
> Historical V2.1 design notes remain archived in [V2_ARCHITECTURE.md](V2_ARCHITECTURE.md); detailed pre-refactor findings and post-refactor measurements live in [REFACTOR_AUDIT.md](REFACTOR_AUDIT.md) and [REFACTOR_REPORT.md](REFACTOR_REPORT.md).

---

## 1. Design Principles & Non-Negotiable Constraints

1. **Zero Third-Party Runtime Dependencies**: Pure Python 3.10+ (3.12 recommended) standard library + SQLite (WAL mode) + Git. Clones run directly with zero `pip install`.
2. **No Import Collision with `synapse.py`**: The core package lives in `synapse_core/` at repository root rather than `src/synapse/`. This preserves direct execution (`python synapse.py ...`, `python -m unittest discover -s tests -t .`, `start-synapse.cmd`) without requiring `PYTHONPATH=src` or editable installs, while preventing Python's root `synapse.py` entry script from shadowing the core package.
3. **Strict Core / Experiment Isolation**: `synapse_core/` has **0** imports from `experiments/`. Experiment harnesses (`experiments/`) depend strictly downward on `experiments.common` and `synapse_core.*`.
4. **Local-First & Privacy-First**: Loopback HTTP (`127.0.0.1:8787`), explicit endpoint configuration, Windows DPAPI or URL-bound `SYNAPSE_KEY_*` environment secrets, `local_only_projects` guardrails, and offline-only sanitized Alpha/Research ZIP bundles.
5. **Honest Metrics**: Unmeasured values remain `None` (`null`), never coerced to `0`.

---

## 2. Layered System Architecture

```mermaid
flowchart TD
    Host["Host Agent / CLI (synapse.py -> synapse_core/cli)"] --> HTTP["Loopback HTTP Server (synapse_core/web)"]
    WebUI["Zero-Build Web Console (web/*)"] --> HTTP
    HTTP --> Svc["TaskService Business Facade (synapse_core/core/service.py)"]
    Svc --> Eng["Engine Coordinator (synapse_core/core/engine.py)"]

    Eng --> Life["TaskLifecycle (core/lifecycle.py)"]
    Eng --> Exec["TaskExecutor (execution/executor.py)"]
    Eng --> Sched["Scheduler & WorkerPool (scheduling/*)"]
    Eng --> Repo["Database & TaskRepository (storage/*)"]
    Eng --> Ver["VerificationService & L1-L5 Gates (verification/*)"]
    Eng --> Tel["Telemetry & Alpha/Research (telemetry/*)"]

    Exec --> Prov["Providers & HTTP Adapters (providers/*)"]
    Exec --> Ctx["AST Context, Budget & Memory (context/*)"]
    Exec --> Cache["Prefix, Decision & Artifact Cache (cache/*)"]
    Exec --> Solv["Multi-Strategy Solver & Planner (solver/*)"]
    Ver --> WT["Git Worktree Isolation (execution/worktree.py)"]

    Repo --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
    Tel --> ResDB[("Research Store (.synapse/research.sqlite3)")]

    Exp["Experiments (experiments/exp001..005 & benchmarks)"] --> ExpCommon["Shared Experiment Infra (experiments/common/*)"]
    ExpCommon --> Prov
    Exp --> Eng
```

> **Note on Standalone Core Libraries**: `synapse_core/verification/security.py`, `synapse_core/storage/backup.py`, and `synapse_core/verification/code_health.py` are tested, reusable stdlib libraries within `synapse_core`, currently invoked by CLI/tests/tools rather than directly wired into `Engine.execute()` hot paths. They are intentionally preserved without misleading diagram arrows.

---

## 3. Package & Module Directory Map

```text
synapse/
├── synapse.py                         # Thin CLI + loopback server launcher (preserves all legacy CLI flags)
├── start-synapse.cmd                  # Windows one-click launcher
├── pyproject.toml                     # Standard project metadata & package declaration
├── synapse_core/                      # Production framework (0 imports from experiments/)
│   ├── common/                        # Shared pure utilities (time, json, net, paths, text, sqlite_utils)
│   ├── core/                          # Engine coordinator, TaskLifecycle state machine, TaskService facade
│   ├── storage/                       # SQLite WAL Database + migrations, TaskRepository, hot backup
│   ├── providers/                     # HTTP transport, UsageInfo parser, /models discovery, Chat/Jev adapter, config/DPAPI
│   ├── context/                       # Python AST slicer, dynamic context budget fitter, project memory, layered prompt builder
│   ├── cache/                         # Prefix hashing, disk fingerprints, decision cache, 7-day artifact cache, affinity queue
│   ├── scheduling/                    # Rule classifier, Jev judge, CircuitBreaker, async Scheduler, WorkerPool scoring
│   ├── solver/                        # 9 strategies, 11 error classes, Progress/LoopGuard, experience store, escalations, auto-decompose, L0-L3 planner
│   ├── execution/                     # TaskExecutor pipeline & Git Worktree isolation
│   ├── verification/                  # VerificationService, L1-L5 quality gates & recovery, built-in Lab, security & code_health libraries
│   ├── telemetry/                     # Async TelemetryCollector, 8-domain analytics, PerfMonitor APM, Alpha/Research offline store
│   ├── cli/                           # Pure stdlib JSON CLI client & output redaction
│   └── web/                           # Single-instance server lock, HTTP routes, LocalServer & Handler
├── experiments/                       # Isolated empirical research harnesses (EXP-001..005)
│   ├── common/                        # Shared config, pricing, CostTracker, checkpoint/resume, Docker sandbox, GPU telemetry, stats
│   ├── benchmarks/                    # Multi-mode compare harness & Level-1 autonomous pilot
│   ├── exp001_002/                    # EXP-001 (cloud offload) & EXP-002 (Jev adaptive scheduling)
│   ├── exp003/                        # EXP-003 2x2x2 factorial ablation & DeepSeek same-model study
│   ├── exp004/                        # EXP-004 Gate-0 verifier, R/K/J pilots, C/DS fair-budget harnesses & CLI
│   └── exp005/                        # EXP-005 frozen paired policy, preflight, AST context/patcher, Docker evaluator & runner
├── benchmarks/                        # Frozen task packages, schedules (CSV), standard_suite.json & pricing template
├── web/                               # Zero-build browser dashboard (HTML/CSS/Vanilla JS)
├── tests/                             # Mirror-structured test suite (unittest discovery)
│   ├── unit/                          # Fast isolated module tests
│   ├── integration/                   # Multi-component, HTTP API, worker pool & V2 workflow tests
│   ├── regression/                    # Portability, legacy DB migration & refactor characterization tests
│   └── experiments/                   # EXP-003/004/005 harness, recovery, policy & preflight tests
├── docs/                              # Architecture docs, metrics spec, audit/refactor reports & EXP-001..005 reports
└── skills/synapse/SKILL.md            # Host coding-agent (Codex / Antigravity / Claude Code) workflow skill
```

---

## 4. Core Module Dependency Matrix (Verified Zero Cycles)

Every Python module inside `synapse_core/` and `experiments/` forms a **strictly acyclic import graph** (`circular_import_count = 0` under both AST analyzers).

| Layer | Subpackage | Direct Internal Dependencies (`synapse_core.*`) | Key Responsibilities |
| :--- | :--- | :--- | :--- |
| **L0 Foundation** | `common` | *(none)* | UTC ISO timestamps, JSON helpers, loopback URL validation, repo-root resolution, text normalization, SQLite PRAGMA/row utilities. |
| **L1 Domain Primitives** | `context` | `common` | Line slicing, SHA-256 cached Python AST extraction (`assembler`), output/window token fitting (`budget`), loopback project memory (`memory`), layered prompt builder (`prompt_builder`). |
| **L1 Providers** | `providers` | `common`, `context` | Redirect-free proxy-bypassing HTTP (`http`), strict `UsageInfo` parsing (`usage`), `/models` & `/health` discovery (`discovery`), Chat/Jev wire adapter (`adapter`), DPAPI & env-bound config (`config`). |
| **L2 Caching & Routing** | `cache` | `common`, `context`, `scheduling.rules` | Stable context normalization (`prefix`), disk file SHA-256 fingerprints (`fingerprint`), exact+similar decision cache (`decision_cache`), 7-day read-only artifact cache (`artifact_cache`), anti-starvation affinity selection (`affinity`). |
| **L2 Scheduling** | `scheduling` | `cache`, `common`, `context`, `providers` | Keyword/effort rules (`rules`), Jev/Chat judge (`judge`), 3-failure/60s breaker (`circuit_breaker`), async lookahead `Scheduler` (`scheduler`), multi-worker scoring `WorkerPool` (`worker_pool`). |
| **L2 Solver & Planning** | `solver` | `common`, `context`, `verification.gates` | 9 strategies (`strategies`), 11 error classes (`errors`), attempts/experience/events store (`store`), Loop Guard (`progress`), auto-subtask split (`decompose`), clustered escalations (`escalation`), L0–L3 DAG blueprints (`planner`). |
| **L2 Storage** | `storage` | `cache`, `common`, `providers`, `scheduling`, `solver` | SQLite WAL `Database` + forward-only V1→V2 schema migrations (`database`), `TaskRepository` CRUD & DAG queries (`task_repository`), hot SQLite backups (`backup`). |
| **L2 Verification** | `verification` | `cache`, `common`, `execution.worktree`, `solver`, `storage` | `VerificationService` (`service`), L1–L5 gates, Protected Test Guard & recovery (`gates`), built-in capability lab (`lab`), security primitives (`security`), AST code-health analyzer (`code_health`). |
| **L2 Telemetry** | `telemetry` | `common`, `solver.errors` | Non-blocking `TelemetryCollector` & 8-domain analytics (`telemetry_core`, `analytics_domains`), HTTP/task APM (`perf_monitor`), offline privacy-scrubbed Alpha/Research exporter & store (`alpha_scrub`, `alpha_export`, `alpha_research`). |
| **L3 Execution** | `execution` | `cache`, `common`, `context`, `providers`, `scheduling`, `solver`, `storage`, `verification` | `TaskExecutor` staged execution pipeline (`executor`) and Git worktree isolation (`worktree`). |
| **L4 Orchestration** | `core` | `cache`, `common`, `execution`, `providers`, `scheduling`, `solver`, `storage`, `telemetry`, `verification` | Slim `Engine` coordinator (`engine`), `TaskLifecycle` action/review/solve state transitions (`lifecycle`), unified `TaskService` API (`service`). |
| **L5 Interfaces** | `web`, `cli` | `web` → `common`, `core`, `providers`; `cli` → `context`, `execution` | Loopback HTTP `LocalServer`/router (`web`), single-instance file/socket lock (`web/lock.py`), pure-stdlib JSON CLI client (`cli/client.py`). |

### Import Convention (Enforcing Zero Cycles)

Inside any subpackage (`synapse_core/*` or `experiments/*`), import sibling modules using explicit submodule paths rather than `from <pkg> import <submod>`:

```python
# Good: direct module edge, zero false cycles through __init__.py
import synapse_core.providers.http as http_mod
from synapse_core.providers.usage import extract_usage

# Avoid inside synapse_core/providers/*:
# from synapse_core.providers import http  # routes via __init__.py
```

---

## 5. Key Lifecycles & Data Flows

### 5.1 Task State Machine (`synapse_core/core/lifecycle.py` & `execution/executor.py`)

```mermaid
stateDiagram-v2
    [*] --> queued : submit() / import_plan()
    queued --> running : claim() [deps ready + no write_files conflict + fencing_token++]
    running --> review : model output ready OR artifact cache hit
    running --> paused : proactive budget auto-split OR truncation auto-split
    running --> failed : preflight fail / model error / runtime exception
    running --> cancelled : action(cancel) during execution
    review --> passed : action(approve) / verify() pass -> store artifact & experience
    review --> failed : action(reject) / verify() fail -> invalidate artifact
    failed --> queued : action(retry) OR action(solve) -> retry child task
    failed --> paused : action(solve) -> decompose subtasks
    failed --> escalated : action(solve) -> Loop Guard / budget exhausted / BLOCKED
    escalated --> queued : resolve_escalation()
    paused --> queued : action(resume)
```

### 5.2 SQLite Schema & Backward Compatibility (`synapse_core/storage/database.py`)

- Default path: `.synapse/tasks.sqlite3` (overridable via `SYNAPSE_DATA`).
- Manages 13 core tables (`configuration`, `tasks` [44 columns], `worker_usage`, `artifact_cache`, `attempts`, `escalations`, `experiences`, `events`, `plans`, `plan_requests`, `adrs`, `telemetry_records`, `experiments`) plus `alpha_meta` when Alpha export settings are initialized.
- `Database.init_schema()` inspects `PRAGMA table_info(tasks)` and applies additive `ALTER TABLE` migrations automatically so legacy V1 databases upgrade cleanly in place without data loss.

---

## 6. Extension Seams for Upcoming DeepSeek Cost Optimization (EXP-006+)

No new cost-optimization policy was added in this refactor, but the architecture now provides clean, isolated extension seams:

1. **Strict Usage & Cache Accounting (`synapse_core/providers/usage.py`)**: `UsageInfo` already captures `prompt_tokens`, `cached_tokens` (both OpenAI `prompt_tokens_details.cached_tokens` and DeepSeek `prompt_cache_hit_tokens`), `completion_tokens`, and `reasoning_tokens` (`completion_tokens_details.reasoning_tokens`) while preserving `None` for missing fields.
2. **Prompt Prefix Ordering & Stability (`synapse_core/context/prompt_builder.py`, `synapse_core/cache/prefix.py`)**: Decoupled from `providers/adapter.py` and `cache/artifact_cache.py`; future prefix caching or prompt compression hooks plug directly into `compose_messages()` and `fit_to_context_window()`.
3. **Budget-Aware Routing & Effort Selection (`synapse_core/scheduling/worker_pool.py`, `synapse_core/scheduling/rules.py`)**: Worker selection scoring (`_is_eligible_pool_worker`, `_score_pool_worker`) and effort selection (`route`) are isolated from HTTP transport and SQLite persistence.
4. **Experiment Cost Guardrails (`experiments/common/cost_tracker.py`, `experiments/common/pricing.py`)**: Reusable pre-call conservative reservation (`CostTracker`), peak/off-peak/no-cache counterfactual billing, and strict remote-spend flags (`resolve_experiment_endpoints`) are ready for EXP-006 without touching EXP-004/EXP-005 runners.

---

## 7. Quick Developer Orientation

- **Run all tests**: `python -m unittest discover -s tests -t . -v`
- **Start local server**: `python -X utf8 synapse.py serve --open`
- **Check server/queue status**: `python synapse.py status --brief --limit 3`
- **Run EXP-004 offline Gate 0**: `python -m experiments.exp004.runner --gate0`
- **Run EXP-005 offline preflight**: `python -m experiments.exp005.preflight --root .synapse/exp005`
- **Run static code-health check**: `python -m synapse_core.verification.code_health` (or call `synapse_core.verification.code_health.analyze_project(".")`)
