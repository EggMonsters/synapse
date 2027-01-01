<div align="center">

# Synapse

**A framework for asynchronous task scheduling across heterogeneous AI compute resources**

*A frontier model breaks work into tasks and stores them in a persistent queue. Smaller models work through the queue in the background. The host agent returns later to review the results.*

[English](README.md) · [简体中文](README_ZH.md)

[![CI](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml/badge.svg)](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-brightgreen)
![SQLite WAL](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

</div>

---

## Can more time on smaller models reduce frontier model usage?

Software engineering is Synapse’s first test case. Suppose you need a code review by tomorrow morning. A frontier model can identify the modules to inspect and define acceptance criteria tonight. The planner can then go offline while a smaller model reviews each module, as long as Synapse and the worker stay online.

**Our hypothesis** is that giving lower-cost models more time can reduce frontier calls and total cost while meeting the same acceptance criteria. A persistent queue lets planning and execution happen at different times. Retries, delays and rework can eat into the savings.

[Quick start](#60-second-quick-start) · [Research questions](#what-have-the-experiments-shown) · [Architecture](#detailed-architecture--technical-reference)

## How the queue connects planning and execution

1. **Plan and enqueue.** The host agent defines tasks that can be reviewed separately, records dependencies and submits them individually with `submit` or as a blueprint with `plan import`. Synapse stores tasks and their status in SQLite.
2. **Run in the background.** Synapse schedules ready tasks according to priority, dependencies and available budget. Independent reviews can run in parallel. A summary that depends on two reviews waits until both have `passed`.
3. **Return to review.** The host checks the results, applies selected changes and runs trusted tests. Failed tasks can be retried, revised or escalated to the host.

The diagram follows one task from submission to review.

![A seven-step Synapse workflow. Read-only cache hits skip generation but still need review. Failed tasks can be retried or escalated to the host.](docs/workflow.svg)

**Routing and optimization.** Python rules classify tasks by default. In **Models & API**, select a Jev or Chat endpoint as the classifier (`设为决策`) for asynchronous predictions with a rules fallback on timeout. Extracting relevant code shortens inputs. Stable prompt prefixes help models reuse their KV cache. A verified read-only result can skip generation on a cache hit and still goes through review.

> [!NOTE]
> **What persists.** The queue and history survive restarts. Interrupted `running` tasks become `failed` and need a retry. Check ready work with `plan buffer`. With the defaults, running `plan replenish` below 3 ready tasks creates or reuses a planning request targeting 10 ready tasks. The host still needs to supply and import the next batch.

## What have the experiments shown?

[EXP-001](docs/EXP_001_002_REPORT.md) came closest to testing the central hypothesis. It used `deepseek-flash` as a proxy for a frontier model and compared two approaches on one five-module project.

| Approach | Cloud calls | Cloud tokens | Wall time | Tests passed |
| :--- | ---: | ---: | ---: | ---: |
| Cloud planning, coding and repair | 14 | 73,859 | 359.25 s | 7/18 |
| Cloud planning, local execution, escalation to cloud | 5 (1 plan, 4 escalations) | 21,953 | 1,309.22 s | 10/18 |

The local model finished 3 of 5 modules independently. Both approaches fell short of passing all tests. The cloud baseline hit the 4,096-token limit on 8 of 13 coding and repair calls. The hybrid run included a 620-second cloud timeout. This single comparison leaves total savings at equal quality unresolved.

| Research question | Evidence | What limits the conclusion? |
| :--- | :--- | :--- |
| Which tasks benefit from splitting? | In [EXP-003](docs/EXP_003_ABLATION_REPORT.md), splitting passed every test in 16/16 runs on one three-module project, versus 3/16 without splitting. Across 20 tasks in [EXP-004-L](docs/EXP_004_L_REPORT.md), fixed splits passed 4 fewer tasks locally at 4,096 tokens and 3 fewer at 8,192. | Splitting can prevent truncation while introducing coordination failures across modules. |
| Does better classification improve delivery? | In [EXP-002](docs/EXP_001_002_REPORT.md), async Jev raised correct classifications from 2/10 to 9/10. Both approaches passed all 10 tasks. Total time rose from 201.24 to 214.66 seconds. | Track delivery, decision latency and timeouts separately. |
| How much do planning and caching save? | In [EXP-003-DS](docs/EXP_003_DEEPSEEK_REPORT.md), both strategies passed 18/18 tests on one project using the same cloud model. Planning and splitting cut estimated cost by about 20%, mostly through fewer output tokens. | Fixed splitting cost 34% more in the cloud in [EXP-004](docs/EXP_004_REPORT.md). Cache hits explain only part of the bill. |
| Does quality hold across consecutive changes? | In [EXP-005](docs/EXP_005_REPORT.md), the candidate policy passed 2 more workflows in the cloud and 1 more locally than the optimized single agent across three repositories. Local runtime rose 21.7%. | Cloud and local models ran in separate groups of 12 pairs each. This leaves the value of handing work between models open. |

### EXP-005 · Two consecutive changes on real open-source repos

[Protocol](docs/EXP_005_PROTOCOL.md) · [Preparation](docs/EXP_005_PREPARATION.md) · [Full report (cloud + local)](docs/EXP_005_REPORT.md)

**Results split sharply by model layer, and gains were modest.** We tested 12 two-stage scenarios across three real Python repositories (`python-dotenv`, `python-semver`, `Click`) in a hardened Docker sandbox (`python:3.12`), comparing an optimized single agent (**A**) against Synapse's default-single-agent candidate policy (**B**, layered prompts, verified read-only review, and cross-file repair without static splitting).

Each primary score counts workflows that passed **all public, hidden, and baseline regression tests in both stages** (automated grading; independent blind review is still pending).

| Model layer (12 pairs each) | A · Single agent | B · Synapse policy | B win / tie / loss (both fail) | Wall time (A → B) | Estimated cost / KV cache |
| :--- | :--- | :--- | :--- | :--- | :--- |
| DeepSeek Flash (cloud) | 6/12 (50.0%) | **8/12 (66.7%)** | 4 / 6 / 2 (2), `p = 0.6875` | 926.9s → 905.8s (**−2.3%**) | `$0.3071` → `$0.2764` (**−10.0%**); KV hit 4.25% → **58.89%** |
| Neutrino-2 + Jev (local) | 6/12 (50.0%) | 7/12 (58.3%) | 1 / 11 / 0 (5), `p = 1.0` | 3,014.6s → 3,667.5s (**+21.7%**) | `$0.00` API; KV hit 0.00% → 0.00% |

- **Cost and regressions.** Cloud arm B saw more KV cache hits, **10.0%** lower estimated peak-rate cost and **32.5%** lower cost per successful workflow. Neither model layer showed new Stage 2 regressions. Several policy changes ran together, so their individual effects remain uncertain.
- **What stayed unverified**: Across all 48 Stage runs for arm B, repeat-failure independent diagnosis triggered **0 times** and read-only review cache reuse hit **0 times** (0 stale hits). Neither mechanism can claim credit for this run.
- **Local runtime.** On long inputs, **40/40** calls to CPU `JevK5-4B` hit the 5-second timeout and fell back to rules, taking about 202 seconds in total. Local arm B also spent about 487 extra seconds on model inference, with 14 repair attempts at `effort=high`.

### EXP-004 · When does splitting a coding task help?

[Experimental protocol](docs/EXP_004_PROTOCOL.md) · [Cloud results](docs/EXP_004_REPORT.md) · [Local results (EXP-004-L)](docs/EXP_004_L_REPORT.md)

**Start with a single agent and measure the trade-off on your own tasks.** In this benchmark, splitting work by module reduced truncation at lower output limits. It also added calls, and the local worker passed fewer tasks.

Each score counts deliveries that passed **all hidden tests**. We used the same 20 tasks for two cloud rounds and one local round per output limit. The limit applies per request.

| Worker and output limit | Optimized single agent | Fixed module split | What changed with splitting |
| :--- | :--- | :--- | :--- |
| DeepSeek Flash · 16,384 | 32/40 (80%) | 33/40 (82.5%) | Estimated peak-rate cost rose **34%** (`$0.3979` → `$0.5333`) |
| Neutrino-2 · 4,096 | 13/20 (65%) | 9/20 (45%) | Truncation events fell from 12 to 1. Total time rose **56.6%** |
| Neutrino-2 · 8,192 | 13/20 (65%) | 10/20 (50%) | Neither group showed truncation. Calls rose from 27 to 79 and total time rose **78%** |

Compare strategies within each row. The cloud pass-rate difference was +2.5 percentage points (95% paired bootstrap interval −7.5 to +12.5). At 8,192 tokens locally, splitting won 1 task, tied 15 and lost 4. These small samples leave the overall effect uncertain. The cloud and local runs used different output limits, execution environments and versions of the C16 test.

- **Routing.** On 50 tasks, Python rules classified 30 correctly, Jev classified 43, and the final policy with fallback classified 41. Track delivery success separately from routing accuracy.
- **Prefix caching.** Moving shared material ahead of the question changed the cross-task token hit rate from 5.23% to 88.83% in the cloud and from 2.47% to 2.51% locally. Check latency on your own backend.
- **Read-only reuse.** On the local three-query sequence, Jev with caching took 1.19% less time on average than rules with caching. The interval included zero. The experiment checked for nonempty text only, so the correctness of reused answers remains unknown.

### What would test the full hypothesis?

A proposed comparison would run the same tasks under four conditions — a frontier model alone, a smaller model alone, one frontier plan followed by smaller workers, and rolling frontier planning with smaller workers. Hold acceptance criteria fixed and gradually extend the workers’ time budget. Measure pass rates, frontier calls and tokens, wall time, human interventions and cost per successful delivery, including local compute, retries and escalations.

**Long unattended runs remain unverified.** Future tests should cover waking the planner, importing new batches and recovering from service restarts or model outages. They should also check for skipped and duplicate tasks over extended runs.

<details>
<summary><strong>Exact Models & Hardware Used in Historical Reports</strong></summary>

*Synapse itself is model-agnostic; fresh installs bind no models or external endpoints.*

- **Local worker (`neutrino-2`)** used an RTX 4060 Laptop GPU (8 GB VRAM), a 16K context window and 4-bit Fermion-KV. EXP-003 capped output at 4,096 tokens per request. EXP-004-L tested both 4,096 and 8,192 tokens and ran generated code in a Docker sandbox on WSL2 Debian 13.
- **Local Classifier (`JevK5-4B`)**: `jevk5-4b-v0.3-q5_k_m` (Apache-2.0 open-weight System One model fine-tuned on **`Qwen3.5-4B`**, `Q5_K_M` GGUF, CPU `/v1/systemone`, single forward pass with calibrated choice probabilities).
- **Cloud Control (`deepseek-flash`)**: Official DeepSeek API model ID for **`DeepSeek-V4.1-Flash`** (`DeepSeek-V4.1-Flash-1214`, `https://api.deepseek.com/v1`), pricing verified on 2026-12-29 (`$0.006/1M` peak cache hit, `$0.30/1M` miss, `$1.20/1M` output; 50% off-peak).

</details>

---

## 60-Second Quick Start

### Prerequisites
- **Python 3.10+** (3.12 recommended — **zero third-party packages required**)
- **Git** (used for isolated task worktrees & safe merging)
- **Any OpenAI-compatible `/v1` endpoint** — local (Ollama, llama.cpp, vLLM, LM Studio, Neutrino, etc.) or cloud API. An optional decision/classifier endpoint (Chat or Jev `/v1/systemone`) can be added later; fresh installs default to deterministic Python rules.

### 1. Clone & Verify (Zero `pip install`)

```bash
git clone https://github.com/EggMonsters/synapse.git
cd synapse
python -m unittest discover -s tests -t .
```

### 2. Launch the Local Dashboard

```bash
python -X utf8 synapse.py serve --open
```

> On Windows, you can also double-click `start-synapse.cmd`. The dashboard binds strictly to `http://127.0.0.1:8787/`. Run `python synapse.py stop` to shut it down.

### 3. Connect Your First Model Endpoint

1. Open **Models & API** (`模型与 API`) in the web dashboard.
2. Add an endpoint name and a Base URL ending with `/v1` (e.g., `http://127.0.0.1:11434/v1` for Ollama or your preferred API).
3. Click **Fetch Models** (`获取模型`) — or type a model ID manually — click **Test**, save, and set it as the **Primary Worker** (`设为主生成`).
4. *(API Keys)* On Windows, keys entered in the UI are encrypted locally via **Windows DPAPI**. On Linux/macOS (or cross-platform setups), bind a process env-var pair like `SYNAPSE_KEY_WORK` + `SYNAPSE_KEY_WORK_URL` and enter only `SYNAPSE_KEY_WORK` in the UI so raw secrets never touch SQLite.

### 4. Delegate Tasks via CLI or Your Coding Agent

From the Synapse checkout, queue two independent reviews. Omit `--wait` to return as soon as each task is queued. Keep the service and worker running. You can close the submitting terminal and come back later.

```bash
python synapse.py status --brief --limit 3
python synapse.py submit "Check dependency handling when claiming tasks" --kind review --file synapse_core/execution/executor.py --target-fn claim
python synapse.py submit "Review cancellation and retry behavior" --kind review --file synapse_core/core/lifecycle.py --target-fn _action_cancel --target-fn _action_retry
```

Use the returned IDs in place of `12` and `13`. Check each finding against the source. If you apply a suggested change, run trusted tests before accepting it.

```bash
python synapse.py show 12
python synapse.py show 13
```

Record the outcome with `approve` or `reject` and evidence (`-e`), or use `verify` to run a trusted test command. To work from another project, use the full path to `synapse.py` and that project’s files. Coding agents can follow [the Synapse skill](skills/synapse/SKILL.md).

---

## Who Is Synapse For?

- **Local GPU users** can queue well-scoped coding, repair, review and documentation tasks for smaller models and review results in batches.
- **Frontier Agent Power Users**: Pair Codex / Claude Code / Antigravity as the architect + verifier while Synapse batches routine subtasks across a heterogeneous worker pool.
- **LLM Systems Tinkerers & Researchers**: Run controlled, repeatable ablation benchmarks (`direct` / `rules` / `jev_only` / `sync` / `async`) with built-in telemetry and zero cloud lock-in.

---

## Detailed Architecture & Technical Reference

### System Architecture

```mermaid
flowchart TD
    Host["Host Agent / CLI (synapse.py -> synapse_core/cli)"] --> HTTP["Loopback HTTP Server (synapse_core/web :8787)"]
    WebUI["Web Dashboard (web/*)"] --> HTTP
    HTTP --> Svc["TaskService Facade (synapse_core/core/service.py)"]
    HTTP --> Eng["Engine Coordinator (synapse_core/core/engine.py)"]
    Svc --> Eng
    Eng --> Life["TaskLifecycle (core/lifecycle.py)"]
    Eng --> Exec["TaskExecutor (execution/executor.py)"]
    Eng --> Sched["Scheduler & WorkerPool (scheduling/*)"]
    Eng --> Repo["Database & TaskRepository (storage/*)"]
    Eng --> Ver["VerificationService & L1-L5 Gates (verification/*)"]
    Eng --> Tel["Async Telemetry & Alpha/Research (telemetry/*)"]
    Exec --> Prov["Providers, Usage & DPAPI/Env Keys (providers/*)"]
    Exec --> Ctx["AST Context, Budget & Memory (context/*)"]
    Exec --> Cache["Prefix, Decision & Artifact Cache (cache/*)"]
    Exec --> Solv["Multi-Strategy Solver & Planner (solver/*)"]
    Ver --> Iso["Git Worktree Isolation (execution/worktree.py)"]
    Repo --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
```

### Core Capabilities

| Pillar | Modules (`synapse_core/`) | What It Does |
| :--- | :--- | :--- |
| **Strategy Modes & Heterogeneous Pool** | `providers/`, `scheduling/worker_pool.py`, `core/engine.py` | Switch between `LOCAL_FIRST` (default), `BALANCED`, and `FAST`, in `single` or `pool` mode. Independent per-worker concurrency, timeouts, daily token budgets, context limits, and 3-failure / 60s circuit breakers. |
| **L0–L3 Blueprints & DAG Scheduling** | `solver/planner.py`, `storage/task_repository.py`, `core/engine.py` | Kahn topological validation, cycle detection, read/write file conflict locks, dependency gating, rolling-horizon buffers, and deduplicated replenishment requests. |
| **3-Layer Caching & Affinity Queue** | `cache/`, `context/prompt_builder.py` | ① Stability-ordered prompt prefixes for KV/Context cache hits; ② Exact + risk-guarded similarity decision cache; ③ 7-day content-addressed artifact cache with disk-fingerprint invalidation for verified read-only tasks (`plan`/`review`/`docs`); ④ Cache-affinity queue with anti-starvation (max 3 skips). |
| **AST Context Assembly** | `context/assembler.py`, `context/budget.py` | `path:start-end` line slicing + `--target-fn` Python AST extraction (imports, interface skeletons, target symbol, SHA-256 cached) with dynamic fitting to each worker's context window. |
| **Multi-Strategy Solver & Loop Guard** | `solver/` | 9 execution strategies, 11 deterministic error classifiers, Progress Detector, Loop Guard, verified-only experience replay, and fingerprint-clustered escalations to frontier AI. |
| **L1–L5 Quality Gates & Worktrees** | `verification/gates.py`, `verification/service.py`, `execution/worktree.py` | Isolated `.synapse/worktrees/task-<id>` branches, write-contract checks, Protected Test Guard (blocks test tampering), `--no-ff` safe merge with automatic abort on conflict, and interrupted-task recovery. |
| **Telemetry, Research & Standalone Utilities** | `telemetry/`, `verification/{security,code_health}.py`, `storage/backup.py` | Non-blocking 8-domain telemetry (strictly separating `measured` / `proxy` / `null`), HTTP/task APM, 100% offline sanitized ZIP packages with isolated `Research Mode`, plus standalone security, code-health, and SQLite hot-backup libraries. |

---

<details>
<summary><strong>Environment Variables & Advanced Configuration</strong></summary>

| Variable | Description | Default |
| :--- | :--- | :--- |
| `SYNAPSE_PORT` | Loopback HTTP server port | `8787` |
| `SYNAPSE_DATA` | Directory for SQLite DBs, lockfile, and worktrees | `./.synapse` |
| `SYNAPSE_MODEL_URL` | Optional built-in generation endpoint Base URL | *(empty)* |
| `SYNAPSE_MODEL` | Optional generation model ID (auto-selected if `/models` returns 1) | *(empty)* |
| `SYNAPSE_REASONING_EFFORT` | Set to `1` only if built-in endpoint supports `reasoning_effort` | `0` (fresh install) |
| `SYNAPSE_JEV_URL` | Optional Jev `/v1/systemone` classifier URL | *(empty)* |

- **Cross-Platform API Keys**: Set a bound pair `SYNAPSE_KEY_<NAME>` and `SYNAPSE_KEY_<NAME>_URL` (must match the exact Base URL) in the server environment, then reference `SYNAPSE_KEY_<NAME>` in the UI.
- **Local Project Memory**: Disabled by default on custom loopback endpoints; opt-in per loopback endpoint only after verifying it does not proxy externally. Never enabled for non-loopback endpoints.
- **Cross-Platform Notes**: Runs cleanly on Windows, Linux, and macOS. Host CPU/RAM telemetry (`perf_monitor.py`) and DPAPI secret encryption are Windows-native and gracefully degrade on Linux/macOS (returning `null` for unsupported host hardware metrics and using `SYNAPSE_KEY_*` env vars for secrets).

</details>

<details>
<summary><strong>Advanced CLI Commands (Worktrees, Blueprints, Analytics, Benchmarks)</strong></summary>

```bash
# Git Worktree isolation & safe merge
python synapse.py worktree create 13
python synapse.py worktree test 13 -- python -m unittest
python synapse.py worktree merge 13
python synapse.py worktree clean 13

# Importing the sample blueprint queues tasks and may incur model charges
python synapse.py plan import benchmarks/standard_suite.json
python synapse.py plan buffer --project synapse-standard-bench-v1
# Request more work below the threshold. The host imports the next blueprint.
python synapse.py plan replenish --project synapse-standard-bench-v1
python synapse.py plan list --project synapse-standard-bench-v1

# 8-domain telemetry analytics & export
python synapse.py analytics
python synapse.py analytics --export csv

# Offline sanitized Alpha packages & isolated Research Mode
python synapse.py alpha preview --incremental
python synapse.py alpha export --incremental --out batch.zip
python synapse.py research import batch.zip
python synapse.py research analyze

# Reproducible benchmarks & ablation studies
# Check worker IDs via: python synapse.py status --brief --limit 3 (or GET /api/providers)
python -m experiments.benchmarks.compare --cache
python -m experiments.benchmarks.compare --ablation --quick
python -m experiments.benchmarks.pilot_level1 --worker <LOCAL_ID>
python -m experiments.exp003.ablation --worker <LOCAL_ID> --judge <JUDGE_ID>
# EXP-004 offline checks for task packages and cache invalidation. No model calls.
python -m experiments.exp004.runner --gate0
# EXP-005 offline preflight & dry-run (zero model calls)
python -m experiments.exp005.preflight --root .synapse/exp005
python -m experiments.exp005.runner --layer cloud --pairs 4
# Cloud control experiments call real external endpoints; copy benchmarks/pricing.example.json first
python -m experiments.exp003.deepseek --provider <CONTROL_ID> --pricing my-pricing.json
```

</details>

<details>
<summary><strong>Project Structure</strong></summary>

```text
synapse/
├── synapse.py                    # Thin CLI + loopback server launcher
├── pyproject.toml                # Package metadata (zero third-party runtime deps)
├── synapse_core/                 # Production core framework (0 reverse deps on experiments/)
│   ├── common/                   # Shared stdlib utilities (time, json, net, paths, text, sqlite)
│   ├── core/                     # Engine coordinator, TaskLifecycle & TaskService business facade
│   ├── storage/                  # SQLite WAL Database + migrations, TaskRepository, hot backup
│   ├── providers/                # HTTP transport, UsageInfo parser, discovery, Chat/Jev adapter, DPAPI/env config
│   ├── context/                  # AST context slicer, dynamic window budget fitter, project memory, prompt builder
│   ├── cache/                    # Prefix hash, disk fingerprint, decision cache, artifact cache, affinity queue
│   ├── scheduling/               # Rules, Jev judge, CircuitBreaker, async Scheduler, WorkerPool
│   ├── solver/                   # 9 strategies, 11 error classes, Loop Guard, experience store, escalations, L0-L3 planner
│   ├── execution/                # Staged TaskExecutor pipeline & Git Worktree isolation
│   ├── verification/             # VerificationService, L1-L5 quality gates, capability lab, security & code_health libs
│   ├── telemetry/                # Async TelemetryCollector, 8-domain analytics, APM monitor, Alpha/Research store
│   ├── cli/                      # Pure stdlib JSON CLI client with output redaction
│   └── web/                      # Single-instance lock, HTTP routes & LocalServer
├── experiments/                  # Isolated empirical harnesses (EXP-001..005 & benchmarks)
│   ├── common/                   # Shared config, pricing, CostTracker, checkpoints, Docker sandbox, GPU telemetry, stats
│   ├── benchmarks/               # Multi-mode compare harness & Level-1 pilot
│   ├── exp001_002/               # EXP-001 & EXP-002 controlled runners
│   ├── exp003/                   # EXP-003 2x2x2 ablation & DeepSeek cost comparison
│   ├── exp004/                   # EXP-004 Gate-0 verifier, R/K/J pilots, C/DS delivery harness & CLI
│   └── exp005/                   # EXP-005 frozen paired policy, preflight, context/patcher, Docker evaluator & runner
├── web/                          # Zero-build browser dashboard (HTML/CSS/Vanilla JS)
├── benchmarks/                   # Standard benchmark suite, EXP-004/005 packages & pricing template
├── docs/                         # Architecture guide, refactor reports, metrics spec & EXP-001..005 reports
├── skills/synapse/SKILL.md       # Host coding-agent skill specification
└── tests/                        # Structured unittest suite (unit / integration / regression / experiments)
```

</details>

---

## Documentation & Reports

- **Architecture & Refactoring**: [Architecture Guide](docs/ARCHITECTURE.md) · [Refactor Report](docs/REFACTOR_REPORT.md) · [Refactor Audit](docs/REFACTOR_AUDIT.md) · [V2.1 Historical Archive (ZH)](docs/V2_ARCHITECTURE.md) · [Telemetry & Metrics Spec (ZH)](docs/METRICS_SPEC.md) · [Research Audit (ZH)](docs/RESEARCH_AUDIT.md)
- **EXP-004** · [Protocol](docs/EXP_004_PROTOCOL.md) · [DeepSeek Flash cloud report](docs/EXP_004_REPORT.md) · [Neutrino-2 local report (EXP-004-L)](docs/EXP_004_L_REPORT.md)
- **Earlier reports**: [EXP-001/002 Report](docs/EXP_001_002_REPORT.md) · [EXP-003 2×2×2 Ablation](docs/EXP_003_ABLATION_REPORT.md) · [EXP-003 Anomalies & Fixes](docs/EXP_003_ANOMALIES_AND_IMPROVEMENTS.md) · [EXP-003 Same-Model Cost Study](docs/EXP_003_DEEPSEEK_REPORT.md)
- **Benchmarks & Integration**: [Standard Benchmark Suite](benchmarks/README.md) · [Pricing Template](benchmarks/pricing.example.json) · [Alpha Testing & Offline Research Guide](docs/ALPHA_TESTING_GUIDE.md) · [Agent Skill Spec](skills/synapse/SKILL.md)

---

## Security & Privacy Guarantees

- **Localhost Only by Default**: Binds to `127.0.0.1` with strict same-origin validation and CSP headers. Never phones home or auto-uploads telemetry.
- **Hard Privacy Boundaries**: Add sensitive repos to `local_only_projects` to forbid any external API routing.
- **Zero-Secret Repo Hygiene**: Runtime databases, locks, and worktrees stay inside `.synapse/` (gitignored).

---

## Contributing & Support

Synapse is in its early open-source stage — every bit of feedback helps enormously:
- **Try it for 5 minutes** against Ollama / llama.cpp / your favorite OpenAI-compatible API and tell us where it breaks.
- **Share a benchmark run** on your hardware using the Benchmark Issue template.
- **Open a PR** — cleanup, refactors, English UI/doc translations, and bug fixes are all welcome (see [CONTRIBUTING.md](CONTRIBUTING.md)).
- If this idea or benchmark data helped you, a **Star** goes a long way toward helping others find it!

## License

Released under the [MIT License](LICENSE).
