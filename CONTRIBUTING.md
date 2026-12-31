# Contributing to Synapse / 参与贡献指南

Thank you for checking out **Synapse**! Fresh eyes, honest feedback, bug reports, clean refactors, and benchmark runs on diverse hardware are all hugely helpful.

感谢关注 **Synapse**！欢迎提 Bug、分享实测数据、参与架构演进或完善跨平台与双语体验。

---

## Quick Dev Setup (Zero `pip install`)

```bash
git clone https://github.com/EggMonsters/synapse.git
cd synapse
python -m unittest discover -s tests -t . -v
```

Python 3.10+ (3.12 recommended) standard library + SQLite + Git is all you need.

---

## Project Layout / 目录导航

Start with [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full module dependency diagram.

- **`synapse.py`** — Thin root CLI & loopback HTTP launcher (`python synapse.py serve|status|submit|...`).
- **`synapse_core/`** — Core framework split by domain (`common`, `core`, `storage`, `providers`, `context`, `cache`, `scheduling`, `solver`, `execution`, `verification`, `telemetry`, `cli`, `web`).
- **`experiments/`** — Controlled empirical harnesses (`common`, `benchmarks`, `exp001_002`, `exp003`, `exp004`, `exp005`).
- **`benchmarks/`** — Frozen task packages, Latin-square schedules, `standard_suite.json`, and pricing templates.
- **`tests/`** — Organized into `unit/`, `integration/`, `regression/`, and `experiments/`.
- **`web/`** — Zero-build browser dashboard (HTML / CSS / Vanilla JS).

---

## Core Engineering Guardrails / 核心工程约定

1. **Zero Third-Party Runtime Dependencies**: Keep `synapse_core/` and `experiments/` pure Python stdlib + SQLite + Git so anyone can clone and run immediately without `pip install`.
2. **Strict Layering & Zero Circular Imports**:
   - `synapse_core/` must **never** import from `experiments/`.
   - Inside packages, import sibling modules via full submodule paths (e.g., `import synapse_core.providers.http as http_mod`) rather than `from synapse_core.providers import http` so static cycle checks stay at `0`.
3. **Loopback & Privacy First**: Never add automatic telemetry uploads, default external endpoints, hardcoded personal paths/domains, or unguarded paid API calls.
4. **Honest Metrics Only**: Unmeasured metrics (`cached_tokens`, `reasoning_tokens`, unsupported host hardware metrics) must stay `None` (`null`) — never coerce missing data to `0`.
5. **Backward-Compatible Storage**: Schema updates in `synapse_core/storage/database.py` must be additive and preserve legacy SQLite databases.
6. **Tests & Verification Required**:
   - Run `python -m unittest discover -s tests -t .` before opening a PR.
   - Add regression tests in the appropriate `tests/{unit,integration,regression,experiments}/` folder.
   - Never weaken assertions or delete tests to mask failures.
   - Check `git diff --check` and confirm `circular_import_count == 0` via `synapse_core.verification.code_health.analyze_project(".")`.

---

## Great First Contributions / 特别欢迎的贡献方向

- **Cross-platform polish**: Linux / macOS hardware metrics (`synapse_core/telemetry/perf_monitor.py`) and end-to-end verification.
- **Modular cleanup**: Splitting `synapse_core/verification/gates.py` or modularizing `web/app.js` while keeping all tests green.
- **English UI & docs**: Translating web console labels (`web/`) and remaining Chinese docs (`docs/`).
- **Hardware & model benchmarks**: Running `benchmarks/standard_suite.json` or `python -m experiments.benchmarks.compare --cache` on Ollama / vLLM / llama.cpp / Apple Silicon and sharing results via Issues.

---

## Pull Request & Commit Guidelines

1. Fork or branch from latest `main` using a focused topic branch (`git checkout -b fix/my-change` or `feat/...`).
2. Keep commits small, single-responsibility, and easy to review or revert (Conventional Commits style: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`).
3. Run the full test suite (`python -m unittest discover -s tests -t .`) and `git diff --check`.
4. Open a PR describing *what* changed, *why*, and *how you verified it*.
