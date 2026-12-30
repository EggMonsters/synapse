<div align="center">

# Synapse

**A local-first, zero-dependency AI engineering task controller & multi-model orchestration framework**

*Let frontier coding agents plan and review — let local or low-cost models execute with atomic decomposition, prefix caching, Git worktree isolation, and deterministic quality gates.*

[English](README.md) · [简体中文](README_ZH.md)

[![CI](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml/badge.svg)](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-brightgreen)
![SQLite WAL](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

</div>

---

## How Synapse handles a task

The host agent breaks down the work and reviews the results. Synapse schedules tasks around dependencies and budgets. Workers draft code or documentation. Follow the center path for a typical run, the left branches for classification and cache reuse, and the right branches for recovery.

![A seven-step Synapse workflow. Read-only cache hits skip generation but still need review. Failed tasks can be retried or escalated to the host.](docs/workflow.svg)

> [!TIP]
> **We strongly recommend adding a classifier**, especially if you describe tasks in natural language without setting `--kind`. In [EXP-002](docs/EXP_001_002_REPORT.md), Python rules correctly classified **2 of 10** tasks without obvious keywords. Adding JevK5 in async mode raised that to **9 of 10**. All 10 tasks passed final review in both runs.
>
> In **Models & API**, add a Jev or Chat endpoint and click **Set as classifier** (`设为决策`) to enable `async` mode. Synapse uses Python rules when no classifier is configured or the prediction times out.

---

## Observed Results (Single-Machine Reproducible Benchmarks)

All numbers below come directly from reproducible scripts in this repository on a single developer machine (no extrapolated or simulated metrics). Read the **Scope & Limitations** right beneath the table before generalizing to other models or workloads.

| Experiment | Baseline | With Synapse | Observed Delta & Scope |
| :--- | :--- | :--- | :--- |
| **Local 16K Model · 2×2×2 Ablation** ([`EXP-003`](docs/EXP_003_ABLATION_REPORT.md), 32 runs, `n=2`/arm, 14 protected L5 tests) | **Cold**: `50%` full pass (`13.0/14`), `240.78 ± 95.03s`<br>**Warm**: `50%` (`13.0/14`), `243.21 ± 98.15s`<br>KV `0.0%` · Routing `1/2 (50%)` | **Cold**: **`100%` (`14.0/14`)**, `244.03 ± 4.99s`<br>**Warm**: **`100%` (`14.0/14`)**, **`174.32 ± 0.10s`**<br>Cross-task KV **`72.0%`** / Warm Radix KV **`89.4%`** · Routing **`4/4 (100%)`** | **+50 pp pass rate** (`0/48` vs `26/29` truncations); warm **-28.3%** wall time (largely from `T4` read-only `artifact_hit` saving ~49s on unchanged code); deterministic replay jitter `±0.10s` (`n=2`, `temp=0`) |
| **Implicit Routing · 10-Task Suite** ([`EXP-002`](docs/EXP_001_002_REPORT.md), 10 keyword-free tasks) | `2/10 (20%)` Python rules<br>Wall `201.24s` · Pass `10/10` | **`9/10 (90%)`** `async` / **`10/10 (100%)`** `sync`<br>`async` Wall `214.66s` · Pass `10/10` | **+70 pp routing accuracy**; `async` hides `38.02s` CPU classification down to **`0.61s`** (`wall - gen`), while upgrading 5 tasks to `medium` adds `+13.51s` generation time (ceiling effect: both arms passed `10/10`) |
| **Same-Model Cloud Cost** ([`EXP-003-DS`](docs/EXP_003_DEEPSEEK_REPORT.md), 5 modules, 18 protected tests, `deepseek-flash`) | `18/18` pass (2 rounds, hit `16384` cap)<br>Cache `53.75%` · Out `21,747` tok<br>Total `$0.027145` | **`18/18` pass** (5/5 first-try, 0 retries)<br>Cache **`81.37%`** · Out **`17,320`** tok<br>Total **`$0.021682`** (Planner `$0.001843` + 5 Workers `$0.019839`) | **-20.13% total API cost (Planner included)**, **-26.1% reasoning tokens**; sensitivity check: **-19.34%** at 40:1 cache ratio, **-10.92%** even at zero cache discount |
| **Runtime Footprint** | Docker / Node / Redis / heavy agent SDKs | **Pure Python 3.10+ stdlib + SQLite WAL + Git** | **Zero `pip install`**, loopback-only web UI (`127.0.0.1:8787`), **252 automated tests** |

**Key Scope & Limitations**:
- **KV Cache Reporting**: Strictly read from backend `usage.prompt_tokens_details.cached_tokens / prompt_tokens` (never locally estimated). True cross-task prefix reuse across distinct tasks is **`72.0%`** (`11,296 / 15,681` tokens sharing a `2,824`-token prefix); warm-run `89.4%–100.0%` reflects multi-prefix Radix KV retention on identical reruns.
- **Artifact Cache Applicability**: Group H's ~49s warm-run drop comes from `T4` hitting the read-only artifact cache (`0ms`). Because file changes automatically invalidate cached artifacts, this gain applies to repeated queries on unchanged modules, not post-edit re-reviews.
- **`0.61s` Async vs Cold Sync Ablation**: `EXP-002` measured `0.61s` (`wall - gen`) under production `Engine` `async` lookahead; `EXP-003` called Jev synchronously per task for strict variable isolation (clean `H vs E` cold delta is `+18.26s`, of which `+13.44s` is sync wait).
- **Early `EXP-001` Caveat**: The `5.07x` output-per-cloud-token figure in `EXP-001` occurred under a `4096` cloud `max_tokens` cap (8/13 truncations) and is not a general multiplier; use `EXP-003-DS` (`16384` cap, 18/18 both arms) for fair cloud comparisons.

<details>
<summary><strong>Exact Models & Hardware Used in Historical Reports</strong></summary>

*Synapse itself is model-agnostic; fresh installs bind no models or external endpoints.*

- **Local Worker (`neutrino-2`)**: Fermion Research's compressed 26.4B looped reasoning model (based on *Inkling-2-Mini* by Thinking Machines Lab, 4.80 GB sub-2-bit weights + **Fermion-KV** 4-bit multi-prefix Radix KV cache), run on Windows 11 · RTX 4060 Laptop GPU (8 GB VRAM) · 32-thread CPU · 31.8 GB RAM at `16K` context, `max_tokens=4096`.
- **Local Classifier (`JevK5-4B`)**: `jevk5-4b-v0.3-q5_k_m` (Apache-2.0 open-weight System One model fine-tuned on **`Qwen3.5-4B`**, `Q5_K_M` GGUF, CPU `/v1/systemone`, single forward pass with calibrated choice probabilities).
- **Cloud Control (`deepseek-flash`)**: Official DeepSeek API model ID for **`DeepSeek-V4.1-Flash`** (`DeepSeek-V4.1-Flash-1214`, `https://api.deepseek.com/v1`), pricing verified on 2026-12-29 (`$0.006/1M` peak cache hit, `$0.30/1M` miss, `$1.20/1M` output; 50% off-peak).

</details>

**Observed Mechanisms**:
1. **Atomic decomposition (`split`) improves reliability on bounded outputs** — in `EXP-003`, splitting 3 modules into atomic contracts reduced 4096-token truncations from `26/29` to `0/48` on the 16K local model, and in `EXP-003-DS` cut cloud reasoning tokens by `26.1%`.
2. **Layered prompt prefix + caching (`split × cache`) reduces redundant prefill and variance** — byte-identical `system` prefixes enable cross-task KV/Context Cache reuse (`72.0%` local, `81.37%` cloud) and remove dynamic-salt output drift.
3. **Host-agent separation (`LOCAL_FIRST`) focuses frontier usage** — your main agent (Codex, Claude Code, Antigravity, etc.) handles blueprints, verification, and clustered escalations while bounded subtasks run on local or lower-cost workers.

---

> [!NOTE]
> ### Honest Disclosure: Built via Vibe Coding
>
> **Synapse is openly a product of vibe coding.** It started from a very practical personal itch — trying to squeeze maximum engineering reliability out of a local GPU while saving expensive cloud coding-agent quota — and was built iteratively through AI-assisted programming.
>
> What that means for you:
> - **What's solid**: Zero external dependencies, loopback-only local HTTP server (nothing phones home), **252 automated tests** verified on both Linux and Windows CI, and reproducible ablation scripts with honest telemetry (never faking unmeasured metrics).
> - **What's rough**: Some modules are long, abstractions evolved organically, and several docs/UI labels are Chinese-first.
> - **Why open-source it now**: The empirical results (`100%` pass rate on a 16K local model, `-20.13%` same-model cloud cost) proved too useful to keep private. If you find rough edges, cleaner refactors, or bugs, **Issues, PRs, and candid feedback are warmly welcome** — see [CONTRIBUTING.md](CONTRIBUTING.md).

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
python -m unittest discover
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

Run from any target project directory (or wire [skills/synapse/SKILL.md](skills/synapse/SKILL.md) into Codex / Antigravity / Claude Code):

```bash
# Check server, worker, and queue status
python /path/to/synapse/synapse.py status --brief --limit 3

# Submit a code-review task with source file context
python /path/to/synapse/synapse.py submit "Audit race conditions in queue cancel/retry" \
  --kind review --file engine.py --wait 300

# Submit a targeted fix using AST extraction (--target-fn) and verbatim output checks
python /path/to/synapse/synapse.py submit "Handle empty input by returning an empty list" \
  --parent 12 --kind fix --file parser.py --target-fn parse --check "def parse" --wait 300

# Verify with trusted project tests, or approve/reject manually
python /path/to/synapse/synapse.py verify 13 --timeout 120 -- python -m unittest
python /path/to/synapse/synapse.py approve 12 -e "Verified against source and reproduction"
```

---

## Who Is Synapse For?

- **Local-GPU Developers**: Offload well-scoped coding, bug-fixing, code reviews, and docs to 16K–32K local models with fewer output-truncation failures and blind retry loops.
- **Frontier Agent Power Users**: Pair Codex / Claude Code / Antigravity as the architect + verifier while Synapse batches routine subtasks across a heterogeneous worker pool.
- **LLM Systems Tinkerers & Researchers**: Run controlled, repeatable ablation benchmarks (`direct` / `rules` / `jev_only` / `sync` / `async`) with built-in telemetry and zero cloud lock-in.

---

## Detailed Architecture & Technical Reference

### System Architecture

```mermaid
flowchart TD
    Host["Host Agent / CLI (client.py) / Web Dashboard (web/*)"] --> HTTP["Loopback HTTP Server (synapse.py :8787)"]
    HTTP --> Eng["Core Controller Engine (engine.py)"]
    Eng --> Prov["Providers & DPAPI / Env Keys (providers.py)"]
    Eng --> Plan["L0-L3 Blueprints & Buffer (planner.py)"]
    Eng --> Sched["CPU-Side Router Scheduler (scheduler.py)"]
    Eng --> Ctx["AST Context & Window Fitter (context_assembler.py)"]
    Eng --> Cache["Layered Prompt & 3-Layer Cache (cache_manager.py)"]
    Eng --> Mem["Local Project Memory (project_memory.py)"]
    Eng --> Solv["Multi-Strategy Solver & Loop Guard (solver.py)"]
    Eng --> Gates["L1-L5 Quality Gates & Recovery (quality_gates.py)"]
    Eng --> Sec["Security Gateway (security_gateway.py)"]
    Eng --> Tel["Async Telemetry & 8-Domain Analytics (telemetry.py)"]
    Gates --> Iso["Git Worktree Isolation (workspace_iso.py)"]
    Eng --> Mod["Chat / Jev Adapters (models.py)"]
    Eng --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
```

### Core Capabilities

| Pillar | Modules | What It Does |
| :--- | :--- | :--- |
| **Strategy Modes & Heterogeneous Pool** | `providers.py`, `engine.py`, `models.py` | Switch between `LOCAL_FIRST` (default), `BALANCED`, and `FAST`, in `single` or `pool` mode. Independent per-worker concurrency, timeouts, daily token budgets, context limits, and 3-failure / 60s circuit breakers. |
| **L0–L3 Blueprints & DAG Scheduling** | `planner.py`, `engine.py` | Kahn topological validation, cycle detection, read/write file conflict locks, dependency gating, rolling-horizon buffers, and deduplicated replenishment requests. |
| **3-Layer Caching & Affinity Queue** | `cache_manager.py` | ① Stability-ordered prompt prefixes for KV/Context cache hits; ② Exact + risk-guarded similarity decision cache; ③ 7-day content-addressed artifact cache for verified read-only tasks (`plan`/`review`/`docs`); ④ Cache-affinity queue with anti-starvation (max 3 skips). |
| **AST Context Assembly** | `context_assembler.py` | `path:start-end` line slicing + `--target-fn` Python AST extraction (imports, interface skeletons, target symbol, SHA-256 cached) with dynamic fitting to each worker's context window. |
| **Multi-Strategy Solver & Loop Guard** | `solver.py` | 9 execution strategies, 11 deterministic error classifiers, Progress Detector, Loop Guard, verified-only experience replay, and fingerprint-clustered escalations to frontier AI. |
| **L1–L5 Quality Gates & Worktrees** | `quality_gates.py`, `workspace_iso.py` | Isolated `.synapse/worktrees/task-<id>` branches, write-contract checks, Protected Test Guard (blocks test tampering), `--no-ff` safe merge with automatic abort on conflict, and interrupted-task recovery. |
| **Security, Telemetry & Offline Research** | `security_gateway.py`, `telemetry.py`, `alpha_research.py`, `perf_monitor.py`, `code_health.py` | SSRF/secret/prompt-injection guardrails, non-blocking 8-domain telemetry (strictly separating `measured` / `proxy` / `null`), SQLite hot backups, and 100% offline sanitized ZIP experiment packages with isolated `Research Mode`. |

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

# Import L0-L3 blueprint & inspect rolling buffer
python synapse.py plan import benchmarks/standard_suite.json
python synapse.py plan buffer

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
python compare.py --cache
python compare.py --ablation --quick
python pilot_level1.py --worker <LOCAL_ID>
python experiment_exp003_ablation.py --worker <LOCAL_ID> --judge <JUDGE_ID>
# Cloud control experiments call real external endpoints; copy benchmarks/pricing.example.json first
python experiment_exp003_deepseek.py --provider <CONTROL_ID> --pricing my-pricing.json
```

</details>

<details>
<summary><strong>Project Structure</strong></summary>

```text
synapse/
├── synapse.py                    # Loopback HTTP server, single-instance lock & CLI entry
├── client.py                     # Pure stdlib JSON CLI client with output redaction
├── engine.py                     # Task queue, DAG gating, pool dispatcher & orchestration
├── providers.py                  # Endpoint configs, DPAPI / env keys, limits & strategy modes
├── scheduler.py                  # CPU-side async/sync/rules decision router & circuit breaker
├── models.py                     # OpenAI Chat Completions & Jev adapters + Laplace routing
├── context_assembler.py          # Line slicing, Python AST extractor & context window fitter
├── cache_manager.py              # Layered prompt ordering, 3-layer cache & affinity scheduler
├── project_memory.py             # Verified project memory recall (opt-in loopback only)
├── planner.py                    # L0-L3 blueprint validation, atomic import & buffer replenish
├── solver.py                     # 9-strategy solver, 11 error classes, Loop Guard & escalations
├── quality_gates.py              # L1-L5 quality gates, Protected Test Guard & recovery
├── workspace_iso.py              # Git worktree isolation, write-contract & safe merge
├── security_gateway.py           # SSRF, secret-leak & prompt-injection defenses
├── telemetry.py                  # Async batch telemetry & 8-domain analytics
├── perf_monitor.py               # HTTP & task-stage APM monitor
├── code_health.py                # Static code-health analyzer
├── backup_manager.py             # SQLite hot backup & restore
├── alpha_research.py             # Offline sanitized ZIP packages & Research Mode
├── lab.py / compare.py           # Built-in capability lab & isolated benchmark harness
├── experiment_config.py          # Explicit endpoint selection for experiments
├── pilot_level1.py               # Level-1 autonomous engineering pilot
├── experiment_exp003_*.py        # EXP-003 factorial ablation & same-model cost benchmarks
├── web/                          # Zero-build browser dashboard (HTML/CSS/Vanilla JS)
├── benchmarks/                   # 12-task standard benchmark suite & pricing template
├── docs/                         # Architecture reference, metrics spec & experiment reports
├── skills/synapse/SKILL.md       # Host coding-agent skill specification
└── tests/                        # Unit, portability & V2 integration test suite
```

</details>

---

## Documentation & Reports

- **Architecture & Specs**: [V2.1 Architecture Reference (ZH)](docs/V2_ARCHITECTURE.md) · [Telemetry & Metrics Spec (ZH)](docs/METRICS_SPEC.md) · [Research Audit (ZH)](docs/RESEARCH_AUDIT.md)
- **Empirical Reports**: [EXP-001/002 Report](docs/EXP_001_002_REPORT.md) · [EXP-003 2×2×2 Ablation](docs/EXP_003_ABLATION_REPORT.md) · [EXP-003 Anomalies & Fixes](docs/EXP_003_ANOMALIES_AND_IMPROVEMENTS.md) · [EXP-003 Same-Model Cost Study](docs/EXP_003_DEEPSEEK_REPORT.md)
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
