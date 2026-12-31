# Contributing to Synapse / 参与贡献指南

Thank you for checking out **Synapse**! Fresh eyes, honest feedback, bug reports, clean refactors, and benchmark runs on diverse hardware are all hugely helpful.

感谢关注 **Synapse**！欢迎提 Bug、分享实测数据、参与架构演进或完善跨平台与双语体验。

---

## Quick Dev Setup / 开发环境

```bash
git clone https://github.com/EggMonsters/synapse.git
cd synapse
python -m unittest discover -s tests -t . -v
```

Python 3.10+ (3.12 recommended) standard library + SQLite + Git is all you need.

推荐使用 Python 3.12 和 Git。克隆后在仓库根目录运行上述命令即可，运行测试无需安装第三方包或配置模型。

---

## Project Layout / 目录导航

Start with [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full module dependency diagram.

- **`synapse.py`** — Thin root CLI & loopback HTTP launcher (`python synapse.py serve|status|submit|...`).
- **`synapse_core/`** — Core framework split by domain (`common`, `core`, `storage`, `providers`, `context`, `cache`, `scheduling`, `solver`, `execution`, `verification`, `telemetry`, `cli`, `web`).
- **`experiments/`** — Controlled empirical harnesses (`common`, `benchmarks`, `exp001_002`, `exp003`, `exp004`, `exp005`).
- **`benchmarks/`** — Frozen task packages, Latin-square schedules, `standard_suite.json`, and pricing templates.
- **`tests/`** — Organized into `unit/`, `integration/`, `regression/`, and `experiments/`.
- **`web/`** — Zero-build browser dashboard (HTML / CSS / Vanilla JS).

目录与依赖关系见[架构指南](docs/ARCHITECTURE.md)。`synapse.py` 是命令行和本机服务的入口，生产代码放在 `synapse_core/`，实验脚本放在 `experiments/`，冻结题包和调度表放在 `benchmarks/`。测试按单元、集成、回归和实验分组，前端资源位于 `web/`。

---

## Core Engineering Guardrails / 核心工程约定

1. **Zero Third-Party Runtime Dependencies**: Keep `synapse_core/` and `experiments/` pure Python stdlib + SQLite + Git so anyone can clone and run immediately without `pip install`.
2. **Strict Layering & Zero Circular Imports**:
   - `synapse_core/` must **never** import from `experiments/`.
   - Import sibling modules by their full paths, e.g. `import synapse_core.providers.http as http_mod`. Keep package initializers safe on first import.
3. **Loopback & Privacy First**: Never add automatic telemetry uploads, default external endpoints, hardcoded personal paths/domains, or unguarded paid API calls.
4. **Honest Metrics Only**: Unmeasured metrics (`cached_tokens`, `reasoning_tokens`, unsupported host hardware metrics) must stay `None` (`null`) — never coerce missing data to `0`.
5. **Backward-Compatible Storage**: Schema updates in `synapse_core/storage/database.py` must be additive and preserve legacy SQLite databases.
6. **Tests & Verification Required**:
   - Run `python -m unittest discover -s tests -t .` before opening a PR.
   - Add regression tests in the appropriate `tests/{unit,integration,regression,experiments}/` folder.
   - Never weaken assertions or delete tests to mask failures.
   - Check `git diff --check` and confirm `circular_import_count == 0` via `synapse_core.verification.code_health.analyze_project(".")`.

提交前请按以下约定自查。

- 核心与实验代码只依赖标准库、SQLite 和 Git。核心代码禁止反向导入实验包。同包模块写明完整路径，例如 `import synapse_core.providers.http as http_mod`。修改 `__init__.py` 时检查首次导入顺序。
- 维持本机回环默认设置，避免自动上传、硬编码个人配置和未经授权的付费调用。缺失的缓存、推理和硬件指标保留为 `None`。数据库迁移应兼容已有数据。
- 在对应子目录补充回归测试，保留原有用例和断言。在仓库根目录运行下列命令，确认测试通过、代码健康报告中 `cycles=0`，且 Git 未报告空白字符错误。

```bash
python -m unittest discover -s tests -t .
python -m synapse_core.verification.code_health
git diff --check
```

---

## Great First Contributions / 特别欢迎的贡献方向

- **Cross-platform polish**: Linux / macOS hardware metrics (`synapse_core/telemetry/perf_monitor.py`) and end-to-end verification.
- **Modular cleanup**: Splitting `synapse_core/verification/gates.py` or modularizing `web/app.js` while keeping all tests green.
- **English UI & docs**: Translating web console labels (`web/`) and remaining Chinese docs (`docs/`).
- **Hardware & model benchmarks**: Running `benchmarks/standard_suite.json` or `python -m experiments.benchmarks.compare --cache` on Ollama / vLLM / llama.cpp / Apple Silicon and sharing results via Issues.

---

可从跨平台监测、质量门禁拆分、前端模块化、文档翻译或不同硬件上的基准验证入手。发布实测数据时请说明硬件、模型和运行参数。

## Pull Request & Commit Guidelines / 提交与合并请求

1. Fork or branch from latest `main` using a focused topic branch (`git checkout -b fix/my-change` or `feat/...`).
2. Keep commits small, single-responsibility, and easy to review or revert (Conventional Commits style: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`).
3. Run the full test suite (`python -m unittest discover -s tests -t .`) and `git diff --check`.
4. Open a PR describing *what* changed, *why*, and *how you verified it*.

从最新的 `main` 创建主题分支。每个提交聚焦一项改动，使用 `fix:`、`refactor:`、`test:` 或 `docs:` 等前缀。完成自查后，在合并请求中说明改动范围、原因、验证结果与未覆盖的环境。
