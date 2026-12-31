# Synapse V2.1 架构参考手册（历史归档）

> [!NOTE]
> 本文档为重构前的 Synapse V2.1 历史设计归档，保留以维持历史实验与原始模块名的可追溯性。
> 最新模块化架构、依赖矩阵与目录导航请查阅 **[ARCHITECTURE.md](ARCHITECTURE.md)**；重构前后对照数据见 **[REFACTOR_REPORT.md](REFACTOR_REPORT.md)**。

> 本文档依据原扁平仓库代码（`engine.py`、`solver.py`、`planner.py`、`quality_gates.py`、`telemetry.py`、`context_assembler.py`、`cache_manager.py`、`workspace_iso.py`、`providers.py`、`scheduler.py`、`models.py`、`synapse.py`、`client.py`）编写，记录 Synapse V2.1 的核心目标、模块边界、数据库 Schema、任务契约与 DAG 生命周期、Solver 求解引擎、五级质量门禁与恢复机制、安全边界及回滚指南。

---

## 1. 核心目标：`LOCAL_FIRST` 与高阶 AI 效能比（HIE）

Synapse V2.1 采用 **纯 Python 3.12 标准库 + SQLite（WAL 模式）** 零重型依赖架构，定位为本机优先的自适应 AI 工程任务控制器。

- **核心原则（`LOCAL_FIRST`）**：新安装使用 Python 规则和用户指定的生成端点，可选 Chat 或 Jev 决策服务。由 Worker 执行高确定性、小粒度的工程任务；在异构并行池（`pool`）下优先饱和本机算力，仅在受控条件下按策略、预算与隐私边界使用远端端点。
- **高阶 AI 效能比（HIE, High-End AI Involvement Efficiency）**：把高阶 AI（宿主架构师或云端强模型）聚焦在**蓝图规划、验收把关、结构化求助工单处理与架构决策（ADR）**上，避免将高阶额度消耗在重复试错与全量上下文搬运中。

### 三种运行策略模式（`solver.STRATEGY_MODES` / `providers.STRATEGY_MODES`）

| 模式 | 标签 | 本机最大尝试次数 `max_local_attempts` | `prefer_local` | `allow_remote_fallback` | `high_end_budget_mode` | `pool` 模式路由加权（`engine.py`） |
| :--- | :--- | :---: | :---: | :---: | :--- | :--- |
| **`LOCAL_FIRST`**（默认） | 本机优先（极限省费） | `5` | `True` | `False` | `escalate_only` | 本机回环 Worker `+80.0` |
| **`BALANCED`** | 均衡模式（局部重试+按需兜底） | `3` | `True` | `True` | `on_stall` | 均衡评分（上下文 + 亲和 + 空闲 + 实证通过率） |
| **`FAST`** | 极速模式（优先高能力模型） | `1` | `False` | `True` | `prefer_high_end` | 非回环或高上下文（`>=32768` 且大于本机）`+60.0` |

> **说明**：在 `pool` 模式下，基础评分还综合：上下文窗口可容纳 `+50.0`（否则 `-100.0`）、同 Worker 缓存亲和 `affinity_score * 0.4`、空闲槽位 `+10.0`、同模型同版本历史实证平滑通过率 `20.0 * (passed + 1) / (total + 2)`、默认主 Worker 微弱破平 `+1.0`。

---

## 2. 系统架构与模块地图

```mermaid
flowchart TD
    Host["宿主代理 / CLI (client.py) / Web 面板 (web/*)"] --> HTTP["本机同源 HTTP 服务 (synapse.py :8787)"]
    HTTP --> Eng["核心控制器 Engine (engine.py)"]
    Eng --> Prov["配置与 DPAPI 密钥 (providers.py)"]
    Eng --> Plan["规划蓝图与缓冲 (planner.py)"]
    Eng --> Sched["CPU 侧决策器 Scheduler (scheduler.py)"]
    Eng --> Ctx["精准上下文与窗口适配 (context_assembler.py)"]
    Eng --> Cache["分层 Prompt 与三层缓存 (cache_manager.py)"]
    Eng --> Mem["同项目本机记忆 (project_memory.py)"]
    Eng --> Solv["求解器 / 循环保护 / 升级 (solver.py)"]
    Eng --> Gates["L1-L5 门禁与恢复 (quality_gates.py)"]
    Eng --> Tel["异步遥测与 8 维分析 (telemetry.py)"]
    Gates --> Iso["Git Worktree 隔离 (workspace_iso.py)"]
    Eng --> Mod["模型与 Jev 适配 (models.py)"]
    Eng --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
```

### 模块职责总表

| 模块 | 职责边界 |
| :--- | :--- |
| `synapse.py` | 本机回环服务（`127.0.0.1:8787`）、`SO_EXCLUSIVEADDRUSE` 与 `server.lock` 单实例锁、同源校验与 CSP 头、全量 REST API 与静态资源分发。 |
| `client.py` | 纯 stdlib CLI 客户端（输出 UTF-8 JSON）；默认省略大体积 `context` 节省宿主 Token（`show ID --full` 可查看）；`verify` 自动对命令参数与输出脱敏。 |
| `engine.py` | 持久化任务队列、`single`/`pool` 派发、Fencing Token 租约保护、DAG 依赖门控、文件读写锁、策略指令注入、Solver/Planner/Recovery/Telemetry/ADR 编排。 |
| `providers.py` | 模型与调度配置持久化（`configuration`）、Windows DPAPI 密钥加解密、Worker 限额（并发/超时/日预算/上下文上限）、`strategy_mode`、`local_only_projects` 与 `high_end_daily_budget` 校验。 |
| `scheduler.py` | 单线程 CPU 侧决策分类（`async`/`sync`/`rules`）；`async` 模式下在有任务运行时后台预分析后续最多 `lookahead`（默认 4）个排队任务；Jev 置信度 `< 0.55` 或超 `timeout`（默认 5s）自动回退 Python 规则；连续失败 3 次按 judge `revision` 熔断 60 秒。 |
| `models.py` | `/models` 与 `/health` 探测、Chat Completions 与 Jev `/v1/systemone` 请求（禁止重定向 `DirectOnly`、绕过代理）、`rule_kind()` 关键词规则、拉普拉斯平滑推理强度路由 `route()`、动态窗口适配调用 `generate()`。 |
| `solver.py` | 9 种执行策略与指令模板、11 类确定性错误分类、`NEEDS_DECOMPOSITION`/`BLOCKED` 信号解析、Progress Detector、Loop Guard、经验库、高阶 AI 聚类求助单与事件流。 |
| `planner.py` | `L0`–`L3` 规划蓝图校验（Kahn 拓扑排序、环检测、并发读写/写写冲突、`risk_map` 受保护路径告警）、`SAVEPOINT` 原子导入、自适应子任务拆分、滚动视野缓冲区与去重补料请求。 |
| `quality_gates.py` | L1–L5 五级门禁、Protected Test Guard、Recovery Manager（重复提交检测、中断任务恢复、孤儿 Worktree 清理）与架构变更影响面分析 `analyze_invalidation`。 |
| `telemetry.py` | 异步批量遥测采集器（`TelemetryCollector`）、8 维实测指标聚合、只读保守优化建议、实验快照管理、隐私脱敏与 JSON / UTF-8 BOM CSV 导出。 |
| `context_assembler.py` | `path:start-end` 行范围切片、Python AST 提取（导入 + 接口骨架 + 目标符号）与 SHA-256 解析缓存（上限 128 项）、保守 Token 估算、动态上下文窗口适配 `fit_to_context_window`。 |
| `cache_manager.py` | 分层稳定度 Prompt 组织、精确 + 风险受控相似（Dice `>= 0.70`，重叠 `>= 4` 词）两级决策缓存、只读工程结果缓存（`plan`/`review`/`docs`，7 天 TTL）、缓存亲和调度（最多跳过最老任务 3 次防饥饿）。 |
| `project_memory.py` | 具名项目已验收历史记忆召回（仅已启用记忆的本机回环端点生效，最多 3 条、单条 280 字符、总计 1200 字符，过滤代码块与日志行，显式标注不可信）。 |
| `workspace_iso.py` | Git Worktree 隔离管理（`.synapse/worktrees/task-<id>`，分支 `synapse/task-<id>`）、写契约校验、`shell=False` 测试执行、`--no-ff` 安全合并（冲突自动 `merge --abort`）与清理。 |
| `lab.py` / `compare.py` | 内置 5 类能力评估基准题与隔离对照评测（`rules`/`sync`/`async`、`--cache`、`--jev-eval`）。 |
| `web/*` | 浏览器控制台（`index.html`、`app.js`、`style.css`、`providers.js`、`providers.css`），含任务总览、能力评估、模型档案、数据分析与模型/API 管理弹窗。 |

---

## 3. SQLite 数据库 Schema 总览

默认数据文件位于 `.synapse/tasks.sqlite3`（可通过环境变量 `SYNAPSE_DATA` 覆盖），初始化时启用 `PRAGMA journal_mode=WAL`，共管理 **13 张表**：

| 表名 | 初始化模块 | 主键 / 唯一约束 | 核心字段与用途 |
| :--- | :--- | :--- | :--- |
| `configuration` | `providers.py` | `id=1` | 单行 JSON 配置：`worker`, `judge`, `mode`, `pool_mode`, `strategy_mode`, `local_only_projects`, `high_end_daily_budget`, `lookahead`, `timeout`, `custom`, `limits`。 |
| `tasks` | `engine.py` | `id` | 任务全生命周期主表（共 40 列）：基础字段（`title`, `prompt`, `project`, `kind`, `effort`, `selected`, `model`, `status`, `created`, `updated`, `ms`, `tokens`, `output`, `error`, `reason`, `checks`, `lab`, `parent`, `evidence`, `scored`）；调度与契约扩展列（`worker`, `judge`, `mode`, `deadline`, `planned`, `revision`, `prompt_tokens`, `cached_tokens`, `context`, `context_hash`, `priority`, `no_cache`, `cache_hit`, `read_files`, `write_files`, `target_function`, `depends_on`, `test_command`, `preferred_worker`）；V2 增量列（`fencing_token`, `strategy`, `attempt_no`, `arch_version`）。 |
| `worker_usage` | `engine.py` | `(day, worker)` | 按 UTC 日期统计每 Worker 每日 `tokens` 与 `calls`，用于 `daily_budget` 与 `high_end_daily_budget` 限额控制。 |
| `artifact_cache` | `cache_manager.py` | `key` (SHA-256) | 已验收只读任务（`plan`/`review`/`docs`）的内容寻址结果缓存：`task_id`, `project`, `kind`, `model`, `revision`, `context_hash`, `output`, `created`, `hits`（默认 7 天 TTL）。 |
| `attempts` | `solver.py` | `id`；索引 `(task_id, attempt_no)` | Solver 每次尝试记录：`strategy`, `worker`, `model`, `revision`, `context_hash`, `error_type`, `error_hash`, `output_hash`, `checks_passed/total`, `tests_passed/total`, `ms`, `tokens`, `status`, `summary`, `created`。 |
| `escalations` | `solver.py` | `id`, `fingerprint UNIQUE`；索引 `(status, updated)` | 聚类去重的高阶 AI 求助工单：`project`, `cluster_key`, `task_ids` (JSON), `title`, `status` (`open`/`resolved`/`dismissed`), `report` (JSON 含 `markdown`、`unblocks_count`、`downstream_task_ids`), `resolution`, `created`, `updated`。 |
| `experiences` | `solver.py` | `id`, `UNIQUE(project, kind, error_type, strategy, model, revision)` | 仅从已验收（`passed`）非评估任务沉淀的有效策略经验：`successes`, `failures`, `note`, `updated`；索引 `(project, kind, error_type)`。 |
| `events` | `solver.py` | `id`；索引 `(task_id, id)` | 结构化事件流：`ts`, `level` (`debug`/`info`/`warn`/`error`), `event_type`, `task_id`, `worker`, `detail`；自动截断保留最新 500 条（`EVENT_RETENTION = 500`）。 |
| `plans` | `planner.py` | `id`；索引 `(project, status)` | 工程规划版本管理：`project`, `version`, `level` (`L0`–`L3`), `title`, `architecture`, `risk_map`, `status` (`active`/`superseded`/`completed`/`archived`/`paused`), `total_tasks`, `created`, `updated`。 |
| `plan_requests` | `planner.py` | `id`；索引 `(project, status)` | 滚动视野去重补料请求：`project`, `reason`, `buffer_ready`, `buffer_target`, `payload`（`synapse.plan_request.v2` 最小上下文 JSON）, `status` (`open`/`closed`/`fulfilled`/`cancelled`), `created`, `updated`。 |
| `adrs` | `engine.py` | `id` | 轻量架构决策记录（ADR）：`project`, `version`, `title`, `decision`, `rationale`, `alternatives`, `revisit_when`, `created`。 |
| `telemetry_records` | `telemetry.py` | `id`；4 个索引 | 29 列（`id` + 28 遥测字段）脱敏遥测事实表，不含任何密钥或完整正文（详见 [METRICS_SPEC.md](METRICS_SPEC.md)）。 |
| `experiments` | `telemetry.py` | `id`；索引 `(created)` | 脱敏实验与基准对照快照：`name`, `kind`, `summary`, `payload` (JSON), `created`。 |

---

## 4. 任务契约（Task Contract）与 DAG 生命周期

### 4.1 任务契约字段与约束

提交单个任务（`POST /api/tasks` / `synapse.py submit`）或通过蓝图批量导入时，每个任务可携带显式工程契约：

- **上下文字段**：
  - `read_files`（最多 40 项，单路径 ≤300 字符）：支持 `path:start-end` 行范围；配合 `target_function`（≤400 字符）时，`context_assembler.py` 对 `.py` 文件按 AST 提取导入、类/函数骨架及目标实现（SHA-256 防重解析），总计截断上限 `36000` 字符。
  - `context`（≤36000 字符）：由 `cache_manager.normalize_context()` 按文件名规范化排序并计算 `context_hash`（SHA-256 前 24 位），保证跨任务共享前缀字节级一致。
- **并发与依赖契约**：
  - `write_files`（最多 40 项）：调度器执行严格文件锁——若待领任务的 `write_files` 与任何 `running` 任务的 `write_files ∪ read_files` 相交，或其 `read_files` 与任何 `running` 任务的 `write_files` 相交，则暂缓领取。
  - `depends_on`（最多 30 个正整数任务 ID）：仅当全部前置依赖状态均为 `passed` 时（`Engine.deps_ready`），任务才进入可调度就绪集。
- **验收与调度控制**：
  - `checks`（≤1500 字符，每行一条逐字检查项）、`test_command`（≤500 字符）、`priority`（`-5` 至 `10`，同层内按 `lab ASC, priority DESC, id ASC` 排序）、`preferred_worker`、`no_cache`、`strategy`（默认 `direct`）、`attempt_no`（`1..100`）、`arch_version`（默认 `v1`）。

### 4.2 规划协议、DAG 校验与滚动视野补料（`planner.py`）

1. **蓝图校验（`validate_blueprint`）**：
   - 校验顶层必填项 `project`（≤120）、`version`（≤64）、`level`（`L0`/`L1`/`L2`/`L3`）、`title`（≤160）及非空 `tasks` 列表（每项必填唯一 `ref`、`title`、`prompt`）。
   - 使用 **Kahn 拓扑排序**（按声明序号 min-heap 确定性破平）验证 `depends_on_refs`：自动拦截自依赖、未知 `ref` 与有向环（环检测失败时通过 DFS 输出具体环路径）。
   - 输出三类非阻塞预警（`warnings`）：无先后依赖关系的并发**写-写冲突**、并发**读-写冲突**、以及写入命中 `risk_map` 的**受保护路径告警**。
2. **原子导入（`import_blueprint`）**：
   - 在 SQLite `SAVEPOINT synapse_import_blueprint` 内完成：可选将同项目同层级既有 `active` 规划置 `superseded`，按拓扑序将 `depends_on_refs` 解析为真实数据库任务 ID 并落库，可选将同项目 `open` 补料请求置 `fulfilled`；任一步骤失败整批回滚。
3. **滚动视野缓冲区（`buffer_status` / `ensure_planning_request`）**：
   - 默认参数 `target=10`、`low_watermark=3`；实时区分无依赖阻塞的 `ready_count` 与被未通过前置依赖阻塞的 `blocked_count`。
   - 当 `ready_count < low_watermark` 时，为该项目生成去重的 `plan_requests`（已存在 `open` 请求时直接复用不重复创建），携带 `protocol: "synapse.plan_request.v2"` 最小上下文载荷（架构摘要、缓冲缺口、最近 15 条已完成摘要、10 条失败/暂停摘要与 25 条在途任务）。
4. **自适应子任务拆分（`split_task_into_subtasks`）**：
   - 将停滞或发出 `NEEDS_DECOMPOSITION` 的父任务拆为串行或显式 DAG 子任务，根子任务自动继承父任务的上游 `depends_on`，通过 `SAVEPOINT` 原子入库并回填 `parent` 外键。

### 4.3 任务状态机

```mermaid
stateDiagram-v2
    [*] --> queued: submit / plan import
    queued --> running: claim (deps_ready + 无文件冲突 + fencing_token++)
    queued --> paused: pause / invalidate(apply=True)
    paused --> queued: resume
    queued --> cancelled: cancel
    running --> cancelled: cancel (迟到结果被 fencing_token 拦截)
    running --> review: 普通任务无错且通过 checks / 命中 artifact_cache
    running --> passed: lab=1 基准题自动评分通过
    running --> failed: 执行报错 / 超上限 / 缺 checks / 异常
    review --> passed: approve / verify(exit=0) -> 存缓存 + 记经验
    review --> failed: reject / verify(失败) -> 驱逐缓存
    failed --> queued: retry (创建新任务, attempt_no+1)
    cancelled --> queued: retry (创建新任务)
    failed --> queued: solve -> retry (新策略子任务, no_cache=True)
    review --> queued: solve -> retry (新策略子任务, no_cache=True)
    failed --> escalated: solve -> escalate / decompose (聚类求助单)
    review --> escalated: solve -> escalate / decompose (聚类求助单)
    escalated --> queued: resume / resolve(resume_tasks=True)
```

---

## 5. Solver 求解引擎：9 策略、Progress Detector、Loop Guard 与求助队列

`solver.py` 与 `Engine.action(task_id, "solve", data)` 协同工作，避免本地模型在同一错误上反复空转。

### 5.1 9 种执行策略与确定性升级阶梯

| 策略名（`STRATEGIES`） | 中文标签 | 核心指导意图 | 是否位于默认阶梯 |
| :--- | :--- | :--- | :---: |
| `direct` | 直接实现 | 按既有接口直接输出简洁可验证实现 | 阶梯第 1 级 |
| `debug_loop` | 报错定向修复 | 针对上一轮失败根因做最小精准修复，禁止重复失效写法 | 阶梯第 2 级 |
| `plan_first` | 先规划再实现 | 先用 3–5 行列出数据结构、边界条件与函数签名再写实现 | 阶梯第 3 级 |
| `example_guided` | 示例对照实现 | 严格遵循给定源码命名风格、签名与异常模式 | 阶梯第 4 级 |
| `rollback_retry` | 回滚换路重试 | 放弃已有偏差路径，回到干净基线换用低耦合思路 | 阶梯第 5 级 |
| `decompose` | 任务拆分 | 停止强行直出，输出 `NEEDS_DECOMPOSITION` 及 2–4 个原子子任务 | 阶梯第 6 级 |
| `test_first` | 测试驱动实现 | 先梳理关键断言与边界用例，再按约束编写实现 | 经验/显式选用 |
| `multi_candidate` | 多方案择优 | 比较至少两种实现路径后输出耦合最低的最终方案 | 经验/显式选用 |
| `experience_reuse` | 复用历史经验 | 参考同项目同类已验证解法并核对当前上下文差异 | 经验/显式选用 |

- **KV 前缀缓存保护**：`engine.py` 在 `strategy != "direct"` 时，将 `solver.strategy_directive(...)`（含上一轮摘要与同项目有效经验）**仅追加到动态 `user` 提示词末尾**，绝不改动 `system` 层稳定前缀。
- **11 类确定性错误分类（`ERROR_TYPES`）**：`empty_output`、`missing_check`、`timeout`、`context_overflow`、`needs_decomposition`、`syntax`、`import_error`、`type_error`、`assertion`、`runtime`、`unknown`。同时通过 `parse_worker_signal()` 识别结构化信号 `NEEDS_DECOMPOSITION` 与 `BLOCKED`（自动跳过代码围栏内文本，避免误判）。

### 5.2 Progress Detector 与 Loop Guard（`evaluate_progress`）

1. **错误与输出哈希归一化**：`hash_error()` 先剥离 ISO 时间戳、临时目录路径、十六进制内存地址与耗时数字后取 SHA-256 前 16 位；`hash_output()` 归一化换行符后取 SHA-256 前 16 位。
2. **有效进展判定（`_step_progress`）**——满足以下任一条即视为本轮有实质进展（`no_progress_streak` 归零）：
   - 当前尝试已洁净通过（`status in ('passed', 'review')` 且无 `error_type`/`error_hash`）；
   - `tests_passed` 严格高于此前所有尝试的最佳值；
   - `checks_passed` 严格高于此前所有尝试的最佳值；
   - 错误阶段推进：由早期编译/导入阶段（`syntax` / `import_error`）推进至后期运行/断言阶段（`assertion` / `runtime`）；
   - 出现历史未见的新 `error_hash`、输出 `output_hash` 未重复且不属于非进展错误类（`empty_output`、`timeout`、`context_overflow`、`needs_decomposition`）。
3. **Loop Guard 熔断条件**——满足任一条即置 `loop_detected = True` 并立刻终止本地试错转升级：
   - **同策略同错**：同一 `strategy` 重复命中历史相同的 `error_hash`；
   - **连续重复输出**：连续两次 `output_hash` 完全一致（或连续两次 `empty_output`）；
   - **连续停滞**：`no_progress_streak >= 2`。

### 5.3 下一步决策链（`choose_next_step`）与高阶 AI 求助队列

`choose_next_step()` 按严格 7 步优先级决策：
1. 检测到 `needs_decomposition` 或 `context_overflow`（未试过 `decompose` 且未达尝试上限 -> 返回 `decompose`；否则 `escalate`）；
2. 达到运行模式本机最大尝试次数（`LOCAL_FIRST=5` / `BALANCED=3` / `FAST=1`）-> `escalate`；
3. Loop Guard 触发 -> `escalate`；
4. 检测到 `BLOCKED` 阻塞信号 -> `escalate`；
5. 命中 `experiences` 经验库（同 `project` + `kind` + `error_type` 且 `successes > failures`，优先同模型同版本、净胜次数与胜率；仅记录经真实 `approve` 变为 `passed` 的非评估任务）；
6. 采纳未尝试过的合法 `jev_hint`；
7. 按 `ESCALATION_LADDER` 顺选下一策略；耗尽则 `escalate`。

**高阶 AI 求助队列（`escalations`）机制**：
- **聚类去重**：按 `cluster_key = "{project}|{error_type}|{scope}"`（`scope` 依次取 `write_files` -> `read_files` -> `context_files` -> `target_function` -> `"general"`）生成 SHA-256 前 24 位 `fingerprint`，同类失败任务合并入同一工单 `task_ids`。
- **最小上下文求助单（`build_escalation_report`）**：自动汇总问题摘要、涉及文件/符号、最近 10 次尝试演进、最多 8 条最小代码定位引用（Traceback 行号/上下文文件头）及 2–4 个定向架构问题，不倾倒整文件源码。
- **下游解除阻塞优先排序**：`engine.py` 沿 `depends_on` 传递闭包计算 `unblocks_count` 与 `downstream_task_ids` 并持久化至工单报告；`list_escalations()` 将 `open` 工单置顶并按 `(unblocks_count DESC, updated DESC, id DESC)` 排序。

---

## 6. 五级质量门禁与恢复机制（`quality_gates.py` + `workspace_iso.py`）

### 6.1 五级质量门禁（L1–L5）

| 级别 | 名称 | 执行函数 | 校验内容与输出口径 |
| :---: | :--- | :--- | :--- |
| **L1** | 静态、语法与写权限门禁 | `run_l1_gate` | ① 对照 `write_files` 检查 Git 变更集（展开未追踪目录），越界报 `write_contract`（`error_type="permission"`）；② **Protected Test Guard** 检查；③ 对变更/指定 `.py` 文件执行 `ast.parse`（`error_type="syntax"`）。 |
| **L2** | 单测门禁 | `run_test_gate("L2", ...)` | 经 `workspace_iso.run_tests(..., shell=False)` 运行指定单元测试命令。 |
| **L3** | 集成门禁 | `run_test_gate("L3", ...)` | 运行集成测试命令并按统一错误分类与计数口径汇总。 |
| **L4** | 回归门禁 | `run_test_gate("L4", ...)` | 运行回归套件，验证无既有功能回退。 |
| **L5** | 验收门禁 | `run_test_gate("L5", ...)` | 运行最终验收命令（配合 `synapse.py verify` 自动记录 `approve`/`reject` 依据）。 |

- **Protected Test Guard（受保护验收测试守卫）**：默认保护模式 `DEFAULT_PROTECTED_TESTS = ("test_*.py", "*_test.py", "tests/*")`（Windows 下采用大小写不敏感匹配防绕过）。无论 `write_files` 如何声明，修改匹配文件均会被拦截（`type="protected_test"`, 提示「受保护验收测试禁止擅自修改」），除非通过 `allow_test_edits` 显式授权或同时指定 `allow_protected=True` 且路径位于 `write_files`。
- **保守测试计数与分类（`parse_test_counts` / `classify_gate_error`）**：支持解析 `unittest`（区分 `@unittest.skip` 与 `skipTest` 保守计数）及 `pytest` 汇总行，并通过锚定异常行正则将失败映射到与 `solver.py` 一致的 `error_type`（避免被测试源码中的 `assertRaises(...)` 误匹配）。
- **Git Worktree 隔离（`workspace_iso.py`）**：通过 `synapse.py worktree create|test|merge|clean ID` 为任务创建独立目录 `.synapse/worktrees/task-<id>` 与分支 `synapse/task-<id>`；合并采用 `git merge --no-ff`，发生冲突时自动 `git merge --abort` 回滚，绝不污染主工作区。

### 6.2 Recovery Manager 与架构变更影响面分析

1. **故障恢复（`recover_workspace` / `POST /api/recovery/run` / `synapse.py recover`）**：
   - **重复活动提交检测**：扫描 `queued`/`running` 任务，按 `(project, prompt, context_hash)` 分组上报重复组（`keep_id` 与 `duplicate_ids`），由宿主/人工决策取消。
   - **中断 `running` 任务安全恢复（绝不隐式重放有副作用的任务）**：
     - `interrupted_action="failed"`（默认）：标记为 `failed` 并记录原因（服务重启 `Engine.__init__` 亦默认将残留 `running` 置 `failed`）；
     - `interrupted_action="queued"`：附显式恢复标记重新入队；
     - `interrupted_action="auto"`：仅对无 `write_files` 且无 `task-<id>` worktree 的只读任务重新入队，对存在写副作用风险的任务标记为 `failed`。
   - **孤儿 Worktree 检测与清理**：扫描 `.synapse/worktrees/task-<id>`，识别任务已终态（`passed`/`failed`/`cancelled`）或记录缺失的孤儿目录；传 `prune_orphans=True` 时调用 `cleanup_worktree` 安全移除工作区并删除临时分支。
2. **架构变更影响面分析（`analyze_invalidation` / `POST /api/recovery/invalidate` / `synapse.py invalidate`）**：
   - 仅检查 `queued` 与 `paused` 任务，将 `read_files`/`write_files`/`context` 引用文件与 `changed_files` 相交者记为 `direct_ids`，沿 `depends_on` 做环安全 BFS 扩展出 `downstream_ids`。
   - 支持干跑预览（`apply=False`）与落库暂停（`apply=True`，将受影响任务置 `paused` 并写入原因「架构基线变更，需重新核对或规划」，记录 `[INVALIDATE]` 事件）。

---

## 7. 安全边界与租约保护

### 7.1 Fencing Token（任务租约保护）

```mermaid
flowchart LR
    C1["claim() 原子领取"] --> T1["fencing_token = COALESCE(fencing_token, 0) + 1"]
    T1 --> E1["执行模型推理（不持有 SQLite 锁）"]
    E1 --> W1{"写回校验 WHERE id=? AND status='running' AND fencing_token=?"}
    W1 -- "匹配 (rowcount=1)" --> OK["落库输出 / 尝试 / 遥测 / 事件"]
    W1 -- "不匹配 (rowcount=0)" --> BLK["拦截过期写回，记录 [FENCING_BLOCKED]"]
```

- 涵盖 `Engine._execute_body()` 的分类更新、缓存命中回放、备注追加、最终结果落库，以及 `_execute_and_release()` 的异常兜底更新；彻底防止任务被取消、恢复重领后遭旧 Worker 迟到响应覆写。

### 7.2 `local_only_projects` 与成本/传输安全边界

- **`local_only_projects` 强隐私隔离**：
  - 在 `providers.py` 中配置并校验（最多 100 项，单项 ≤120 字符，禁控制字符，自动去重）。
  - 在 `Engine._select_worker_for_task()` 中对 **`single` 与 `pool` 模式同时强制生效**：凡属隐私列表中的项目，只允许派发至回环地址（`is_loopback(url)` 为 `True`）的 Worker，即使任务显式传了远端 `preferred_worker` 也会被拦截。
  - `claim()` 在两种模式下统一扫描就绪候选，避免隐私项目任务排在队首时阻塞其他普通项目任务（无队头阻塞）。
- **`high_end_daily_budget` 成本熔断**：配置为 `1..10000` 时，累计当日 UTC `worker_usage` 中全部非回环 Chat 端点的 `calls`；达上限后自动禁止向非回环端点派发新任务，本机回环 Worker 不受影响。另支持单 Worker 粒度的每日 Token 上限 `daily_budget`。
- **本地记忆不外泄**：`project_memory.recall()` 仅在本机回环端点启用项目记忆后激活，自定义端点默认关闭，绝不将同项目历史记忆发送给远端 API；共享源码与历史参考均明确标注为不可信数据材料。
- **本机服务与密钥保护**：
  - HTTP 服务仅绑定 `127.0.0.1`，严格校验 `Host` 与 `Origin` 本机同源（否则 403），强制响应头 `Content-Security-Policy`、`X-Content-Type-Options: nosniff`、`Cache-Control: no-store`。
  - 模型请求禁用 HTTP 重定向（`DirectOnly`）并绕过系统代理（`ProxyHandler({})`）。
  - Windows 下 API Key 经 DPAPI（`CryptProtectData`）按当前用户加密存储，HTTP 接口仅返回 `has_key: bool`；修改端点 URL 时强制重新输入或清除密钥，防密钥被指向新地址窃取。
  - 外部命令（`workspace_iso.run_tests`、`client.py verify`）均采用 `shell=False`；`verify` 对敏感 CLI 参数（`--api-key`/`--token` 等）与输出凭据自动脱敏。

---

## 8. V2.1 HTTP API 与 CLI 速查

> 所有 HTTP 路由仅允许本机同源访问；POST 请求体需为 `application/json`（常规上限 150 KB，`/api/plans/import` 上限 512 KB）。

| 领域 | HTTP 路由 | 对应 CLI 命令（`python synapse.py ...`） |
| :--- | :--- | :--- |
| 状态与任务 | `GET /api/state`、`GET /api/tasks/<id>`、`POST /api/tasks` | `status [--brief]`、`show ID [--full]`、`submit ...`、`wait ID...`、`verify ID -- <cmd>` |
| 任务生命周期与 Solver | `POST /api/tasks/<id>/(approve\|reject\|retry\|cancel\|pause\|resume\|solve)` | `approve`、`reject`、`retry`、`cancel`、`pause ID`、`resume ID`、`solve ID [--mode ...] [--wait]` |
| 模型与策略配置 | `GET /api/providers`、`POST /api/providers/(save\|select\|delete\|test)` | 面板「模型与 API」弹窗（支持 `pool_mode`/`strategy_mode`/`local_only_projects`/`high_end_daily_budget`/`worker_limits`） |
| 规划与缓冲 | `GET /api/plans`、`GET /api/plans/buffer`、`POST /api/plans/import`、`POST /api/plans/replenish` | `plan import FILE`、`plan buffer`、`plan list`、`plan replenish` |
| 升级求助与事件 | `GET /api/escalations`、`POST /api/escalations/<id>/resolve`、`GET /api/events` | `escalations list`、`escalations resolve ID --resolution ... [--resume-tasks]` |
| 架构决策（ADR） | `GET /api/adrs`、`POST /api/adrs` | `adr list`、`adr add --title ... --decision ...` |
| 恢复与失效分析 | `POST /api/recovery/run`、`POST /api/recovery/invalidate` | `recover [--prune-orphans] [--interrupted-action ...]`、`invalidate -f PATH [--apply]` |
| 遥测与导出 | `GET /api/analytics`、`GET /api/analytics/export?format=json\|csv` | `analytics [--project ...] [--days N] [--export json\|csv --out PATH]` |
| 工作区隔离与评估 | `POST /api/lab`、`POST /api/stop` | `lab [effort]`、`worktree create\|test\|merge\|clean ID`、`stop` |

---

## 9. 回滚与降级指南

Synapse V2.1 在存储层坚持**只增不删、向后兼容**：所有 V2 能力表均为独立新表，`tasks` 仅追加 4 个带默认值的列，`configuration` 自动兼容旧 JSON 缺省字段。

### 9.1 运行期无痛降级（无需回退代码）

1. **回退至单机简约模式**：通过面板「模型与 API」或 `POST /api/providers/select` 设置：
   - `pool_mode = "single"`（关闭异构并行池）
   - `strategy_mode = "LOCAL_FIRST"`
   - `mode = "rules"`（跳过外部 Jev 分类，仅用本机 Python 规则）
   - `high_end_daily_budget = 0`
   - 不调用 `solve` 时，常规任务默认以 `strategy="direct"` 线性执行，行为与 V1 保持一致。
2. **蓝图或架构变更误操作止损**：
   - 先用 `python synapse.py invalidate -f <变更文件>`（不加 `--apply`）预览受影响任务，再决定是否 `--apply` 批量暂停；误暂停的任务可用 `python synapse.py resume <ID>` 恢复入队。
   - 异常中断后执行 `python synapse.py recover --interrupted-action failed` 核查中断任务与重复提交，确认安全后再加 `--prune-orphans` 清理孤儿 worktree。
   - Git Worktree 合并若引入问题，因合并固定使用 `--no-ff`，可直接执行 `git revert -m 1 <merge_commit>` 精确撤销该任务改动。

### 9.2 版本级回滚（代码与数据库备份）

1. **安全停服**：运行 `python synapse.py stop`（若有 `running` 任务会拒绝停服，请先等待完成或 `cancel`）。
2. **完整备份数据目录**：备份 `.synapse/tasks.sqlite3`（如存在 `-wal`/`-shm` 文件一并备份）及必要的工作区变更。
3. **检出目标版本并重启**：切换 Git 分支/提交后运行 `python synapse.py serve`。
   - 历史 `tasks` 主表记录保持可读；若需在完全干净的环境对比验证，可通过环境变量 `SYNAPSE_DATA=<新目录>` 启动隔离实例，避免影响原库。
