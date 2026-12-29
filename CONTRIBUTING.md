# Contributing to Synapse / 参与贡献指南

Thank you for checking out **Synapse**! Because Synapse was built rapidly through vibe coding and is now entering its open-source cold-start phase, **fresh eyes, honest feedback, bug reports, clean refactors, and benchmark runs on diverse hardware** are all massively helpful.

感谢关注 **Synapse**！本项目由 Vibe Coding 快速迭代而成，正处于开源冷启动阶段，非常欢迎大家提 Bug、晒实测数据、做代码重构或完善跨平台与双语体验。

---

## Quick Dev Setup (Zero `pip install`)

```bash
git clone https://github.com/EggMonsters/synapse.git
cd synapse
python -m unittest discover -v
```

That's it — Python 3.10+ (3.12 recommended) standard library + Git is all you need.

## Core Design Guardrails / 核心约定

1. **Zero Third-Party Runtime Dependencies**: Keep the core runtime pure Python stdlib + SQLite + Git so anyone can clone and run immediately.
2. **Loopback & Privacy First**: Never add automatic telemetry uploads, default external endpoints, or hardcoded personal paths/domains.
3. **Honest Metrics Only**: Unmeasured metrics must stay `null` (`None`) — never fabricate estimates as real measurements.
4. **Tests Required**: Run `python -m unittest discover` before opening a PR and add regression tests for bug fixes or new behaviors.

## Great First Contributions / 特别欢迎的贡献方向

- **Cross-platform polish**: Linux / macOS hardware metrics (`perf_monitor.py`) and end-to-end testing.
- **English UI & docs**: Translating web console labels (`web/`) and architecture docs (`docs/`) to English alongside Chinese.
- **Modular refactoring**: Splitting large vibe-coded modules (`engine.py`, `solver.py`, `quality_gates.py`, `web/app.js`) into cleaner units while keeping all 252+ tests green.
- **Hardware & model benchmarks**: Running `benchmarks/standard_suite.json` or `compare.py` on Ollama / vLLM / llama.cpp / Apple Silicon and sharing results via Issues.

## Pull Request Process

1. Fork the repo and create a focused branch (`git checkout -b fix/my-change`).
2. Keep changes scoped and clean.
3. Run `python -m unittest discover` and confirm all tests pass.
4. Open a PR describing *what* changed, *why*, and *how you verified it*.
