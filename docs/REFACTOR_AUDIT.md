# Synapse 全项目代码审计与重构方案（REFACTOR AUDIT）

> **审计基线**：Git 分支 `main` @ `5e5109a`（重构工作分支 `ai/gemini-refactor`，独立工作树 `E:\Projects\Tools\synapse-worktrees\gemini-refactor`）  
> **运行环境**：Python 3.12.1（纯标准库 + SQLite + Git，零第三方依赖）  
> **审计方式**：静态 AST / Tokenizer 全仓扫描（`audit_metrics.py` + 内置 `code_health.py`）与人工逐模块源码核验相结合。下文所有指标均明确标注「工具测量」或「人工判断」。

---

## 一、重构前基线快照（工具测量）

### 1.1 代码规模与分层占比

| 代码分类 | Python 文件数 | 物理行数 | 有效代码行（Tokenizer eLOC） | 占 Core+Experiments 比例（eLOC） |
| :--- | :---: | :---: | :---: | :---: |
| **生产核心框架（Core）** | 20 | 19,746 | 17,743 | **62.2%** |
| **实验执行与基准脚本（Experiments）** | 10 | 11,842 | 10,773 | **37.8%** |
| **测试套件（Tests）** | 25 | 11,117 | 9,364 | — |
| **公开基准题库（`benchmarks/`）** | 252 | 12,221 | 9,753 | — |
| **非题库项目合计（Core+Exp+Tests）** | **55** | **42,705** | **37,880** | — |
| **全仓合计（含题库）** | **307** | **54,926** | **47,633**（`code_health.py`: 47,385） | — |

> 注：`alpha_research.py`（用户侧 `synapse.py alpha`/`research` CLI 与 Web UI 功能）与 `lab.py`（`synapse.py lab` / `/api/lab` 内置自测探针）经人工核验属于生产核心功能，计入 Core。`benchmarks/exp004/problems/` 含 C01–C20 的 starter/reference/public_tests/hidden_tests 题库源码（252 文件），作为冻结实验资产保持原状。

### 1.2 复杂度、重复度与依赖健康基线

| 指标 | 工具测量结果 | 来源工具 |
| :--- | :--- | :--- |
| 测试基线（`python -m unittest discover -s tests -t .`） | **314/314 通过（100%）**，耗时 26.574s | `unittest` |
| 最大单文件行数（全项目） | `exp004_runner.py`（3,380 物理行 / 3,082 eLOC） | AST 扫描 |
| 最大单文件行数（Core） | `alpha_research.py`（2,326L）、`telemetry.py`（2,323L）、`engine.py`（2,116L） | AST 扫描 |
| 最大单函数长度 | `telemetry.py::_compute_analytics_from_dataset`（**718 行**） | AST 扫描 |
| 最大函数圈复杂度（CC） | `telemetry.py::_compute_analytics_from_dataset`（**CC=294**；`code_health.py`: 281） | AST / `code_health.py` |
| 平均圈复杂度（全仓 1,957 函数） | `5.69`（高复杂度函数 196 个） | `code_health.py` |
| 循环依赖数量（SCC） | **1 组**：`cache_manager.py <-> models.py` | AST & `code_health.py` |
| 重复函数组（`code_health.py`） | 全仓 73 组（含题库 starter/reference 对照）；**非题库 13 组**（含 12 处 `now`/`utc_now`、4 处 `_parse_json_list`、3 处 `_table_exists` 等） | `code_health.py` |
| 跨模块私有成员访问（非测试） | **33 处**（其中 `exp005_runner.py` 调用 `exp004_runner._*` 达 **15 处**，涉及 6 个私有函数） | AST 扫描 |
| 裸 `except:` 数量 | **0 处** | AST 扫描 |
| 未使用的 `import` 候选 | **7 处**（均已人工复核确认无副作用或动态引用） | AST 扫描 + 人工核验 |
| Core 反向依赖 Experiments | **0 处**（剔除误分类的 `lab.py`/`alpha_research.py` 后，确认核心无反向依赖） | 人工核验 |

### 1.3 现有模块依赖图与关键结构缺陷

1. **根目录平铺膨胀**：30 个核心与实验 `.py` 文件全部堆在仓库根目录，缺少清晰的包分层边界，新开发者与多 AI 协同难以快速定位职责。
2. **核心循环依赖**：`models.py` 依赖 `cache_manager.compose_messages()`，同时 `cache_manager.py` 反向依赖 `models.rule_kind()`，形成 `cache_manager <-> models` 循环导入。
3. **超大单体与高复杂度集中**：
   - `telemetry.py::_compute_analytics_from_dataset`（718L, CC=294）、`_load_filtered_dataset`（206L, CC=122）、`generate_recommendations`（220L, CC=72）
   - `alpha_research.py::ResearchStore.analyze`（485L, CC=229）、`_build_export_bundle`（427L, CC=190）、`import_zip_bytes`（252L, CC=76）
   - `engine.py::Engine._execute_body`（526L, CC=137）、`Engine.action`（275L, CC=81）、`Engine._select_worker_for_task`（90L, CC=60）
   - `planner.py::_validate_and_normalize_blueprint`（410L, CC=122）、`split_task_into_subtasks`（188L, CC=71）
   - `synapse.py::Handler.dispatch`（362L, CC=106）——Web 路由分发、参数校验、业务逻辑与 HTTP 响应耦合在单一巨型方法内
   - `exp004_runner.py`（3,380L）与 `exp005_runner.py`（2,226L）——协议执行、Docker 沙箱、计费追踪、检查点恢复、GPU 采样全部混写
4. **实验间紧耦合**：`exp005_runner.py` 直接导入 `exp004_runner.py` 中 17 个符号，其中 6 个为私有函数（`_atomic_write_json`、`_build_pricing_fingerprint`、`_check_resume_engine_compat`、`_guard_checkpoint_path`、`_safe_sample_gpu_telemetry`、`_update_checkpoint_section`）；`experiment_exp003_ablation.py` 与 `experiments_exp001_exp002.py` 直接调用 `pilot_level1._run_git` 与 `compare._auto_baseline_effort`。
5. **跨模块公共能力多份拷贝**：时间函数（12 份）、JSON 列表解析（5 份）、回环地址判断（4 份）、路径规范化与文件头解析（5 份）、SQLite 元数据辅助（3 份）、字符串截断（3 份）、原因拼接（2 份）、计价加载与弹性重试（2 份）、Git 子进程封装（2 份）。
6. **文档与实现漂移**（人工核验）：
   - `README.md` / `README_ZH.md` 架构图绘制 `Engine -> security_gateway.py`，但实际代码中 `engine.py` 并未导入 `security_gateway.py`（后者目前为独立安全原语模块）。
   - `docs/V2_ARCHITECTURE.md` 记录 `tasks` 表为 40 列（实际已扩展至 44 列含 `temperature`）、`choose_next_step` 为 7 步（实际已增至 8 步含非零温度回退）、调度模式仅列 3 种（实际已支持 5 种含 `jev_only`/`direct`），且遗漏 `perf_monitor.py`、`alpha_research.py`、`backup_manager.py`、`security_gateway.py`、`code_health.py`。

---

## 二、逐项分类审计清单

分类说明：
- **KEEP**：架构合理或属受保护资产，保持原功能/原位置不变
- **REMOVE**：经静态与人工双重核验确无引用或属冗余代码，可安全删除
- **MERGE**：存在多份重复实现，合并至单一可信公共模块
- **SPLIT**：文件或函数职责过载/圈复杂度过高，按领域拆分为低耦合模块
- **MOVE**：调整目录层级归位至新包结构，并确保向后兼容或更新引用
- **REVIEW**：存在兼容风险、尚未接入主链路或需人工确认边界，保守保留并记录

### 2.1 KEEP（保留）

| 文件路径 | 审计说明 | 调用依据 | 处理方案 | 风险 |
| :--- | :--- | :--- | :--- | :--- |
| `synapse.py`（入口定位） | 根目录主入口，承载 `python synapse.py ...` 与 `start-synapse.cmd` | 用户 CLI、Windows 快捷脚本、`tests/test_v2_integration.py`、`tests/test_alpha_research.py`、`tests/test_perf_monitor.py` | 保留在仓库根目录，仅作为薄启动器委托至 `synapse_core.web` 与 `synapse_core.cli`，并导出兼容符号（`PORT`/`BASE`/`DATA`/`ROOT`/`Handler`/`LocalServer`/`workspace_lock`/`serve`/`main`） | 低 |
| `start-synapse.cmd` | Windows 一键启动脚本 | 调用 `python -X utf8 synapse.py serve --open` | 原样保留 | 无 |
| `web/*` | 浏览器静态控制台（HTML/JS/CSS） | `synapse.py` 静态资源表 `ASSETS` 直接读取 `ROOT / "web" / name` | 原样保留目录位置与 REST API 契约 | 无 |
| `benchmarks/*` | EXP-004 20 题库、EXP-005 排程表、定价样例与标准套件 | EXP-004 Gate 0、EXP-005 Preflight、历史实证复现 | 原样冻结保留，严禁修改题库与排程 | 无 |
| `docs/EXP_*.md`、`docs/METRICS_SPEC.md`、`docs/ALPHA_TESTING_GUIDE.md`、`docs/RESEARCH_AUDIT.md`、`docs/research/*` | EXP-001 至 EXP-005 历史研究证据（含失败与负面结果）与调研文档 | README 链接及文档间交叉引用 | 保留原始路径与历史结论，不删改负面证据 | 无 |
| `skills/synapse/SKILL.md` | 宿主代理协同技能规范 | `AGENTS.md`、外部 AI 代理 | 保留位置，仅同步更新重组后的实验脚本命令参考 | 低 |
| `tests/` 现有 314 条用例逻辑 | 覆盖队列、调度、缓存、门禁、安全、遥测、备份、EXP-004/005 等关键契约 | CI（`.github/workflows/ci.yml`） | 保留全部断言与覆盖率，不得删减测试或放宽断言；按分类整理至 `tests/unit/`、`integration/`、`regression/`、`experiments/` | 低 |

### 2.2 REMOVE（经核验可安全删除）

| 文件路径 | 问题 | 调用依据（工具+人工核验） | 修改方案 | 风险 |
| :--- | :--- | :--- | :--- | :--- |
| `models.py:124` `last_decision_margin()` | 2 行废弃读取器，已被 `pop_decision_margin()` 完整替代 | 全仓 AST + 正则搜索：定义外 **0 次引用**（测试与生产均只调用 `clear_decision_margin` / `pop_decision_margin`） | 在迁移 `providers/judge` 时安全删除 | 极低 |
| `code_health.py:23` `import sys` | 未使用的标准库导入 | 全文件无 `sys` 引用 | 删除该导入 | 无 |
| `experiment_exp003_ablation.py:31,50` `import math`, `import solver` | 未使用的导入 | 全文件无 `math`/`solver` 引用 | 删除该两处导入 | 无 |
| `experiments_exp001_exp002.py:50` `import providers` | 未使用的导入 | 全文件无 `providers` 引用 | 删除该导入 | 无 |
| `pilot_level1.py:41` `import models` | 未使用的导入 | 全文件无 `models` 引用 | 删除该导入 | 无 |
| `tests/test_exp003_improvements.py:14` `import cache_manager` | 测试中未使用的导入 | 全测试文件无引用 | 删除该导入 | 无 |
| `tests/test_exp005_runner.py:9` `import subprocess` | 测试中未使用的导入 | 全测试文件无引用 | 删除该导入 | 无 |
| `tests/__init__.py` UTF-8 BOM (`U+FEFF`) | 文件首字节含不可见 BOM，导致 `ast.parse`（UTF-8 读取）报 `SyntaxError` | 审计脚本实测触发 `SyntaxError: invalid non-printable character U+FEFF` | 重写为空 UTF-8（无 BOM）文件 | 无 |
| 根目录平铺旧模块（迁移完成且全部引用切至新包后） | 重组后根目录保留 29 个平铺模块会造成双源维护与导航混乱 | 仅在所有生产代码、实验与测试全部切换至 `synapse_core.*` 和 `experiments.*` 并验证通过后清理 | 分阶段：中间提交保持向后兼容，最终在 `chore: remove verified dead code` 中移除旧平铺文件并更新文档与路径对照表 | 中（须全量测试与 CLI/实验入口验收） |

### 2.3 MERGE（合并重复实现）

| 涉及文件路径 | 重复问题 | 调用依据 | 修改方案 | 风险 |
| :--- | :--- | :--- | :--- | :--- |
| `alpha_research.py`, `cache_manager.py`, `engine.py`, `planner.py`, `quality_gates.py`, `solver.py`, `telemetry.py`, `exp004_runner.py`, `experiment_exp003_ablation.py`, `experiment_exp003_deepseek.py`, `experiments_exp001_exp002.py`, `pilot_level1.py` | `now()` / `utc_now()` 重复定义 **12 次**；`today_utc()` 重复 **2 次**；`_parse_ts()` 完全相同重复 **2 次** | `code_health.py` 重复检测组 #1、#6 | 合并至 `synapse_core/common/time_utils.py`（`utc_now`, `today_utc`, `parse_iso_ts`），各模块统一导入 | 极低 |
| `engine.py`, `planner.py`, `quality_gates.py`, `solver.py`, `telemetry.py` | `_parse_json_list()` 重复 **5 次** | `code_health.py` 重复检测组 #2 | 合并至 `synapse_core/common/json_utils.py`（`parse_json_list`, `atomic_write_json`） | 极低 |
| `providers.py`, `telemetry.py`, `engine.py`, `compare.py` | `is_loopback_url()` / `is_loopback()` / `ensure_loopback()` 重复 **4 次** | `code_health.py` 重复检测组 #10 | 合并至 `synapse_core/common/net.py`（`is_loopback_url`） | 极低 |
| `alpha_research.py`, `planner.py`, `quality_gates.py`, `telemetry.py` | `_table_exists()`（3 次）、`_fetch_dicts()`（3 次）、`_table_columns()`（2 次）重复 | `code_health.py` 重复检测组 #5、#9 | 合并至 `synapse_core/storage/sqlite_utils.py` | 极低 |
| `cache_manager.py`, `context_assembler.py`, `engine.py`, `planner.py`, `quality_gates.py`, `solver.py` | 路径规范化（去 `./`、统一 `/`、剥离 `(L1-L2)`/`(AST:...)` 后缀与行范围）及 `FILE_HEADER_RE` 重复 **6 处** | 源码比对完全同构 | 合并至 `synapse_core/common/paths.py`（`normalize_rel_path`, `clean_path_list`, `extract_context_files`, `FILE_HEADER_RE`, `get_repo_root`） | 低（保留各调用点原有限长与校验异常语义） |
| `planner.py`, `project_memory.py`, `solver.py`, `engine.py`, `quality_gates.py` | `_truncate()` 重复 **3 次**；`_append_reason()` 重复 **2 次**；`_strip_matching_quotes()` 重复 **2 次** | AST 名称冲突 + `code_health.py` 组 #8 | 合并至 `synapse_core/common/text.py` | 极低 |
| `workspace_iso.py`, `pilot_level1.py` | `_run_git()` 重复 **2 次**，且 `experiment_exp003_ablation.py` 与 `experiments_exp001_exp002.py` 跨模块调用 `pilot_level1._run_git` | AST 私有属性访问扫描（8 处） | 统一使用 `synapse_core/execution/worktree.py::run_git`（公开函数） | 低 |
| `exp004_runner.py`, `experiment_exp003_deepseek.py` | `load_pricing()`（计价 JSON 严格校验）与 `chat_resilient()` 重复定义 | AST 名称冲突 + 源码逐行比对 | 合并至 `experiments/common/pricing.py` 与 `experiments/common/cost_tracker.py`，保持异常类型与校验规则 100% 一致 | 低 |
| `exp004_runner.py` -> `exp005_runner.py` | EXP-005 直接复用 EXP-004 的 17 个符号（含 6 个 `_` 私有函数：检查点原子写、引擎兼容校验、GPU 采样、定价指纹、路径守护等） | `deep_audit.py` 跨模块引用清单 | 全部抽离至 `experiments/common/`（`checkpoint.py`, `cost_tracker.py`, `endpoints.py`, `telemetry_hw.py`, `sandbox.py`, `stats.py`），EXP-004 与 EXP-005 均从 `experiments.common` 导入，彻底消除 EXP-005 对 EXP-004 的反向/内部依赖 | 中（需重点验证 EXP-004 恢复测试与 EXP-005 预检/dry-run） |

### 2.4 SPLIT（拆分职责）

| 文件路径 | 问题与测量指标 | 调用依据 | 修改方案 | 风险 |
| :--- | :--- | :--- | :--- | :--- |
| `engine.py`（2,116L） | 核心巨型上帝类，混合 DB Schema/迁移、Task CRUD、Worker 健康监控与池选路由、排队领取与文件锁、任务执行与重试/拆分/升级生命周期、恢复与分析委托；`_execute_body` 526L (CC=137)、`action` 275L (CC=81)、`_select_worker_for_task` 90L (CC=60) | `synapse.py`、实验脚本、11 个测试文件 | 按职责拆分为：`storage/database.py` + `storage/task_repository.py`（`TaskRepository`）、`scheduling/worker_pool.py`（`WorkerPool`）、`execution/executor.py`（`TaskExecutor`）、`core/lifecycle.py`（`TaskLifecycle`）、`verification/service.py`（`VerificationService`）、`core/service.py`（`TaskService`）；`core/engine.py` 保留薄协调入口 `Engine` 并维持对外接口与 `_generate` 钩子不变 | 中（需充分的基线特征测试护航） |
| `models.py`（294L）与 `providers.py`（331L） | 职责混杂：HTTP 传输、模型发现、用量解析、规则分类（`rule_kind`）、推理强度路由（`route`）、Prompt 构建调用（`generate`）、供应商配置与 DPAPI 加密混放；且与 `cache_manager.py` 存在循环依赖 | 13 个模块 + 10 个测试文件 | 拆分为：`providers/http.py`、`providers/config.py`、`providers/discovery.py`、`providers/usage.py`、`providers/adapter.py`；将 `rule_kind`/`route` 移至 `scheduling/rules.py`，将 `decision_margin`/`jev_accept`/`decision` 移至 `scheduling/judge.py`，彻底消除循环依赖，并为后续 DeepSeek 成本优化预留清晰的用量解析与适配器扩展点 | 中 |
| `cache_manager.py`（526L） | 4 种不同职责缓存耦合在同一文件：Prompt Prefix 分层组装、决策缓存、已验收只读结果缓存+源文件指纹校验、队列亲和调度 | `engine.py`, `models.py`, `scheduler.py`, `quality_gates.py`, `exp004_runner.py` | 拆分为：`context/prompt_builder.py`（分层 Prompt 组装）、`cache/prefix.py`（规范化与上下文哈希）、`cache/decision_cache.py`（精确+风险受控相似决策缓存）、`cache/fingerprint.py`（源文件 SHA-256 指纹与失效核验）、`cache/artifact_cache.py`（已验收只读产物缓存）、`cache/affinity.py`（亲和评分与防饥饿调度） | 低-中 |
| `scheduler.py`（181L） | 调度循环、意图分类入口、规则回退、熔断器状态与 Worker 预取耦合 | `engine.py`, `tests/test_scheduler.py` | 提取通用 `scheduling/circuit_breaker.py`（Judge 与 Worker 池共用），分离 `scheduling/rules.py`、`scheduling/judge.py` 与 `scheduling/scheduler.py`，保持默认调度顺序、超时 5s、3 次失败熔断 60s 行为完全一致 | 低 |
| `solver.py`（1,945L） | 策略定义、错误分类与信号解析、Progress/Loop Guard、自动子任务拆分、求助工单聚类、SQLite 持久化与事件流全部集中在单文件 | `engine.py`, `alpha_research.py`, `exp005_policy.py`, 4 个测试文件 | 拆分为 `synapse_core/solver/` 子包：`strategies.py`、`errors.py`、`progress.py`、`decompose.py`、`escalation.py`、`store.py`，通过 `__init__.py` 聚合导出稳定 API | 低 |
| `synapse.py`（513L） | `Handler.dispatch` 单函数 362L (CC=106)，HTTP 路由、同源安全头、查询参数校验、文件锁与 CLI 启动耦合 | `start-synapse.cmd`、Web 前端、`client.py`、3 个测试文件 | 拆分至 `synapse_core/web/lock.py`、`synapse_core/web/routes.py`（按路由表/领域分派函数拆解）、`synapse_core/web/server.py`；根目录 `synapse.py` 保留薄入口与向后兼容导出 | 低-中 |
| `client.py`（1,220L） | CLI 参数解析、脱敏工具、HTTP 传输与 18 个子命令处理耦合于单文件 | `synapse.py`, 2 个测试文件 | 拆分至 `synapse_core/cli/`：`http_client.py`、`redaction.py`、`commands.py`、`parser.py`、`entrypoint.py` | 低 |
| `telemetry.py`（2,323L） | `_compute_analytics_from_dataset` 长达 718L (CC=294)，为全仓最高复杂度函数；同时包含采集器、8 域聚合、优化建议与导出 | `engine.py`, `alpha_research.py`, 2 个测试文件 | 拆分为 `synapse_core/telemetry/`：`collector.py`、`analytics.py`（拆出各域计算 helper）、`advisor.py`、`exporter.py`，公开原 `alpha_research` 所需的 `load_provider_meta`/`is_local_worker`/`classify_reason` 接口，消除跨模块私有调用 | 中 |
| `alpha_research.py`（2,326L） | Alpha 脱敏导出（`_build_export_bundle` 427L, CC=190）与 Researcher 离线分析库（`ResearchStore.analyze` 485L, CC=229）耦合于单文件 | `synapse.py`, 2 个测试文件 | 拆分为 `synapse_core/telemetry/alpha_export.py` 与 `synapse_core/telemetry/research_store.py`，切分导出收集与多维聚合子函数 | 中 |
| `quality_gates.py`（1,958L） | L1–L5 门禁、AST 测试目标预检、Recovery Manager 与架构失效分析混在同一大文件 | `engine.py`, `planner.py`, `exp004_runner.py`, 2 个测试文件 | 拆分为 `synapse_core/verification/gates.py`、`preflight.py`、`recovery.py`、`invalidation.py` | 低-中 |
| `planner.py`（1,442L） | `_validate_and_normalize_blueprint` 410L (CC=122)，混合风险表解析、任务规范化、Kahn 拓扑/环检测与冲突告警 | `engine.py`, 实验脚本, 2 个测试文件 | 移入 `synapse_core/solver/planner.py` 并将蓝图校验拆为独立子步骤函数 | 低 |
| `exp004_runner.py`（3,380L）与 `exp005_runner.py`（2,226L） | 实验公共能力与实验专有流程混写，单文件均超 2,200 行 | `tests/test_exp004_*.py`, `tests/test_exp005_*.py` | 公共能力抽入 `experiments/common/`；EXP-004 拆为 `experiments/exp004/{gate0.py,pilots.py,runner.py}`；EXP-005 拆为 `experiments/exp005/{policy.py,preflight.py,context.py,sandbox.py,runner.py}`，严格保持协议口径、随机序列、预算与检查点格式不变 | 中 |

### 2.5 MOVE（调整目录）

为彻底避免 `synapse.py` 与同名 `synapse` 包导入冲突，同时保留项目「**零 `pip install`、克隆即运行 `python synapse.py` 与 `python -m unittest discover -s tests -t .`**」的核心承诺，核心包命名为顶层 **`synapse_core/`**（而非会导致 `import synapse` 冲突或强依赖 `PYTHONPATH=src` 的 `src/synapse/`），并配套标准 `pyproject.toml`。

| 原路径 | 目标路径 | 理由 | 风险 |
| :--- | :--- | :--- | :--- |
| `engine.py` | `synapse_core/core/` + `storage/` + `scheduling/` + `execution/` + `verification/` | 拆解核心上帝类，建立清晰分层 | 中 |
| `models.py`, `providers.py` | `synapse_core/providers/` + `synapse_core/scheduling/` | 隔离供应商适配与调度决策 | 中 |
| `scheduler.py` | `synapse_core/scheduling/` | 归入调度与路由域 | 低 |
| `cache_manager.py` | `synapse_core/cache/` + `synapse_core/context/prompt_builder.py` | 分离前缀构建与缓存管理 | 低 |
| `context_assembler.py`, `project_memory.py` | `synapse_core/context/` | 归入上下文提取、预算与项目记忆域 | 低 |
| `solver.py`, `planner.py` | `synapse_core/solver/` | 归入求解与规划域 | 低 |
| `workspace_iso.py` | `synapse_core/execution/worktree.py` | 归入执行与工作区隔离域 | 低 |
| `quality_gates.py`, `lab.py`, `security_gateway.py`, `code_health.py` | `synapse_core/verification/` | 归入验证、门禁、安全与代码健康域 | 低 |
| `backup_manager.py` | `synapse_core/storage/backup.py` | 归入存储与备份域 | 低 |
| `telemetry.py`, `perf_monitor.py`, `alpha_research.py` | `synapse_core/telemetry/` | 归入遥测、性能监控与离线研究导出域 | 低 |
| `client.py` | `synapse_core/cli/` | 归入 CLI 域 | 低 |
| `synapse.py` 内 HTTP 服务部分 | `synapse_core/web/`（根目录 `synapse.py` 保留为入口） | 分离 Web 服务实现与根入口 | 低 |
| `experiment_config.py` | `experiments/common/config.py` | 实验端点隔离配置归入实验公共层 | 低 |
| `compare.py`, `pilot_level1.py` | `experiments/benchmarks/` | 基准对照与 Level-1 试点归入实验层 | 低 |
| `experiments_exp001_exp002.py` | `experiments/exp001_002/runner.py` | EXP-001/002 实验归档隔离 | 低 |
| `experiment_exp003_ablation.py`, `experiment_exp003_deepseek.py` | `experiments/exp003/` | EXP-003 实验归档隔离 | 低 |
| `exp004_runner.py` | `experiments/exp004/` | EXP-004 隔离并拆分 | 中 |
| `exp005_policy.py`, `exp005_preflight.py`, `exp005_runner.py` | `experiments/exp005/` | EXP-005 隔离并解除对 EXP-004 内部依赖 | 中 |
| `tests/test_*.py` | `tests/unit/`, `tests/integration/`, `tests/regression/`, `tests/experiments/` | 按测试类型分层组织，保持 `python -m unittest discover -s tests -t .` 全量自动发现 | 低 |

### 2.6 REVIEW（存在兼容风险或需人工复核，本次保守保留）

| 文件/模块 | 问题与观察 | 依据 | 建议处理方式 | 风险 |
| :--- | :--- | :--- | :--- | :--- |
| `security_gateway.py`（1,310L） | 功能完整且有 17 个单元测试，但目前生产链路 `engine.py`/`synapse.py`/`workspace_iso.py` 均未调用（`prod_importers=[]`），且 `README.md` 架构图误标为已接入 `Engine` | AST 引用扫描 + 人工核验 | **严禁删除**（受安全机制保护条款约束）。移入 `synapse_core/verification/security.py` 保留完整接口，并在文档中如实标注为「已实现、待接入主执行链路的独立安全原语库」，供后续迭代接入 | 低（保留原行为，修正文档误导） |
| `backup_manager.py`（232L） | SQLite 在线热备份/校验/恢复实现完善（11 个单元测试），但未暴露 CLI 子命令或 HTTP 路由（`prod_importers=[]`） | AST 引用扫描 | **保留并移入 `synapse_core/storage/backup.py`**，供后续在 CLI/运维中挂载 | 低 |
| `code_health.py`（1,165L） | 内置静态代码健康度分析器（13 个单元测试），未接入 CLI/Web（`prod_importers=[]`） | AST 引用扫描 | **保留并移入 `synapse_core/verification/code_health.py`**，本次重构还可直接用其校验重构前后复杂度与循环依赖变化 | 低 |
| `providers.py:109-113` 旧版隐式默认端点（`127.0.0.1:8765`, `neutrino-2`, `127.0.0.1:8792`） | 硬编码了历史本地模型名与端口，但仅在旧数据库缺失 `endpoint_version` 字段时生效（由 `test_portability.py::test_existing_install_preserves_custom_endpoints_and_mode` 保护） | `tests/test_portability.py` 回归测试明确依赖此兼容层 | **保留旧库兼容逻辑**，隔离为具名常量（`LEGACY_DEFAULT_MODEL_URL` 等）并注释清楚仅用于 `endpoint_version` 缺失的 V1 遗留配置迁移 | 中（删除会破坏旧用户升级兼容性） |
| `models.py:21` `_DECISION_STATE = threading.local()` | 线程局部可变全局状态用于把 `decision()` 计算出的置信度边际传给 `Scheduler.ask()` | `scheduler.py:72-74`、`tests/test_scheduler.py` | 保留原 `decision()` 三元组签名兼容旧调用方，同时在内部提供结构化 `DecisionResult` 返回类型，减少全局隐式状态耦合 | 低 |
| `context_assembler.py:11-12` `_PARSE_CACHE` 模块级全局字典 | 模块级进程内 AST 解析缓存（上限 128 项），通过锁保护并提供 `clear_parse_cache()` | `tests/test_cache.py`、`context_assembler.py` | 封装为轻量 `AstParseCache` 类（模块保留默认实例及兼容函数），降低全局可变状态散落 | 低 |
| `tests/` 对旧模块路径与实验脚本直接导入 | 历史外部脚本或使用者习惯执行 `python exp004_runner.py --gate0` 或 `python compare.py --cache` | `README.md`, `skills/synapse/SKILL.md` | 本次将实验脚本迁移至 `experiments/` 后，统一在文档与 `SKILL.md` 中更新为 `python -m experiments.exp004.runner --gate0` / `python experiments/exp004/runner.py --gate0`，并在报告中明确列出所有迁移路径对照 | 中（需在最终交付清单明确告知审阅者） |
| `web/app.js` 等前端静态文件 | `CONTRIBUTING.md` 提及 `web/app.js` 较大，但本次任务聚焦 Python 架构重构 | 本次范围约束 | **保持原样不动**，列入后续技术债清单，避免引入无测试覆盖的前端回归 | 低 |
| `exp005_runner.py` 硬编码 Docker 镜像名 `synapse-exp005:py312-rc` | 受 EXP-005 预注册协议冻结的容器镜像标识（支持命令行 `--image` 覆盖） | `docs/EXP_005_PROTOCOL.md`, `exp005_preflight.py` | **必须保留**默认值以确保历史实验可复现性 | 无 |

---

## 三、测试缺口与特征测试补强计划

现有 314 条测试覆盖度良好（无空断言测试；`tests/test_exp004_recovery.py` 两处封装调用 `check_terminal_timeout()` 内部均有完整断言），但在拆分核心模块前，以下高风险回归面建议先补充特征测试（Commit #2）：

1. **老版本 SQLite 数据库迁移与只读兼容**：验证含老 Schema（缺少 V2 新增列、缺少 `endpoint_version`）的数据库副本在 `Engine` 初始化后能自动无损迁移并完整读取旧任务。
2. **并发写文件冲突保护与 DAG 依赖门控**：验证多任务在 `pool` 模式下对同一 `write_files`/`read_files` 互斥、前置 `depends_on` 未 `passed` 前绝不提前领取。
3. **Provider 用量提取与错误处理统一性**：验证 OpenAI `prompt_tokens_details.cached_tokens`、DeepSeek `prompt_cache_hit_tokens`、`completion_tokens_details.reasoning_tokens` 及非法/越界值归一化行为，为后续 DeepSeek 成本优化建立回归护栏。
4. **缓存命中与源文件修改后精确失效**：验证真实磁盘文件变更后 `artifact_cache` 立即失效且不返回过期内容。
5. **根目录 `synapse.py` CLI 与 HTTP 服务端到端契约**：验证 `synapse.py` 启动参数、`/api/state` ETag 304、同源 403 拦截及子命令路由不受重构影响。

---

## 四、分阶段低风险重构路线图（对应 Git 提交序列）

1. `docs: audit architecture and technical debt` —— 落盘本审计报告（当前提交）。
2. `test: capture existing behavior before refactoring` —— 补齐核心契约特征测试，锁定基线行为。
3. `refactor: consolidate shared utilities` —— 建立 `synapse_core/common/` 与 `pyproject.toml`，合并 12 处时间、5 处 JSON、4 处回环校验、6 处路径规范化及 SQLite/文本公共函数。
4. `refactor: isolate model providers and adapters` —— 拆分 `synapse_core/providers/`、`synapse_core/context/`、`synapse_core/cache/`，**消除 `cache_manager <-> models` 循环依赖**。
5. `refactor: separate scheduling and execution` —— 拆分 `synapse_core/scheduling/`（含 `WorkerPool`、`CircuitBreaker`、`Scheduler`）、`synapse_core/solver/`（含 `planner`）、`synapse_core/execution/`（`TaskExecutor`、`worktree`）。
6. `refactor: extract storage and task lifecycle` —— 拆分 `synapse_core/storage/`（`TaskRepository`、迁移、备份）、`synapse_core/verification/`（门禁、恢复、安全、代码健康、`VerificationService`）、`synapse_core/telemetry/`（拆解 718L/CC=294 聚合与 Alpha/Research）、`synapse_core/core/`（`TaskLifecycle`、`TaskService`、`Engine`）、`synapse_core/cli/` 与 `synapse_core/web/`。
7. `refactor: isolate experiment infrastructure` —— 抽离 `experiments/common/` 公共层，将 EXP-001..005 及基准脚本隔离至 `experiments/`，彻底消除 EXP-005 对 EXP-004 内部私有函数的依赖。
8. `chore: remove verified dead code` —— 将全部测试与内部引用切换至规范包路径，按分类整理 `tests/` 目录，删除已核验死代码（`last_decision_margin`、未使用 import、BOM 及退役的根目录平铺旧文件）。
9. `docs: update architecture and contributor guides` —— 输出 `docs/ARCHITECTURE.md`、`docs/REFACTOR_REPORT.md`（含前后量化对照）、更新 `CONTRIBUTING.md`、`README.md`、`README_ZH.md` 与 `skills/synapse/SKILL.md`。
