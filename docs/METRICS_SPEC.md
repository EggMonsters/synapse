# Synapse V2 遥测数据规范与指标计算口径说明（METRICS SPEC）

> 本文档严格依据 `telemetry.py`、`engine.py`、`synapse.py`、`client.py` 与 `web/index.html` 编写，定义 Synapse V2 遥测存储 Schema、8 大分析域的精确 SQL/Python 计算公式、**实测 / 代理 / 未接入（`None`）** 三态边界、隐私脱敏规则、JSON/CSV 导出规范以及 Dashboard「数据分析」与 CLI 使用指南。

---

## 1. 核心计量原则（三态严格分离）

`telemetry.py` 在所有聚合结果与导出文件中强制执行以下四条不变量：

1. **严禁伪造与混算**：
   - **实测指标（`measured`）**：直接由数据库真实记录计算；样本量为 0 时返回 `None`（绝不填 `0` 假装已测）。
   - **代理指标（`proxy`）**：因系统无法观测宿主侧外部人工对话，必须显式标注 `proxy_metric: true`、`metric_type: "proxy"` 与口径说明（典型例子：`overview.high_end_ai_calls`）。
   - **不可测 / 未接入指标（`unavailable` -> `None`）**：明确返回 `None` 并附原因字段（如 `api_cost_usd: None`「未配置单价，不估算」、`power_kwh: None`「本机未接入功耗传感器」；无采样时 `queue_wait_ms.avg_ms: None`，**严禁用 `updated - created` 估算排队等待**）。
2. **三层缓存严格分离**：后端 `kv_prefix_cache`、决策缓存 `decision_cache_hits` 与工程结果缓存 `artifact_cache_hits` 独立建项、独立计算分母，绝不混合为一个模糊的“总缓存命中率”。
3. **非阻塞异步落库**：`TelemetryCollector` 使用有界队列（`max_queue=2048`，队列满时丢弃并递增 `dropped`，绝不阻塞模型派发）+ 后台守护线程 `synapse-telemetry` 批量 `executemany` 写入（默认 `flush_interval=0.5s` 或 `batch_size=32` 条触发一次事务，遇 SQLite 锁竞争最多重试 3 次）。调用 `Engine.analytics()` / `export_analytics()` 前会主动 `flush(timeout=1.5)` 确保查询可见最新记录。
4. **旧库平滑兼容**：聚合前通过 `_table_exists` 检查 11 张关联表（`tasks`, `worker_usage`, `artifact_cache`, `attempts`, `escalations`, `plans`, `plan_requests`, `events`, `telemetry_records`, `experiments`, `configuration`），缺失可选 V2 表时优雅返回 `None` 或 `available: false`，不抛异常。

---

## 2. 遥测数据 Schema 与清理策略

### 2.1 `telemetry_records` 表（29 列：`id` + 28 个白名单列 `TELEMETRY_COLUMNS`）

| 列名 | SQLite 类型 | 清洗与取值约束（`sanitize_record`） | 语义说明 |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY` | 自增 | 记录主键 |
| `ts` | `TEXT` | 脱敏文本，≤48 字符，缺省填 UTC ISO-8601（毫秒） | 事件时间戳 |
| `event_type` | `TEXT` | 脱敏文本，≤64 字符 | 事件类型（如 `task_execute`、`escalate`、`loop_guard`） |
| `project` | `TEXT` | 脱敏文本，≤120 字符 | 项目名称 |
| `task_id` | `INTEGER` | 整数或 `NULL` | 关联任务 ID |
| `parent_id` | `INTEGER` | 整数或 `NULL` | 上游父任务 ID |
| `attempt_no` | `INTEGER` | 非负整数或 `NULL` | 当前求解尝试序号 |
| `worker` | `TEXT` | 脱敏文本，≤64 字符 | 执行 Worker ID（如 `local` 或自定义 UUID） |
| `model` | `TEXT` | 脱敏文本，≤160 字符 | 模型 ID |
| `revision` | `TEXT` | 脱敏文本，≤64 字符 | 模型配置修订版本 |
| `kind` | `TEXT` | 脱敏文本，≤32 字符 | 任务类型（`plan`/`code`/`fix`/`review`/`docs`） |
| `strategy` | `TEXT` | 脱敏文本，≤64 字符 | Solver 执行策略（如 `direct`、`debug_loop`） |
| `strategy_mode` | `TEXT` | 脱敏文本，≤32 字符 | 运行策略模式（`LOCAL_FIRST`/`BALANCED`/`FAST`） |
| `experiment` | `TEXT` | 脱敏文本，≤120 字符 | 可选实验标签 |
| `duration_ms` | `INTEGER` | 非负整数或 `NULL` | 执行耗时（毫秒） |
| `queue_wait_ms` | `INTEGER` | 非负整数或 `NULL` | 真实采样的队列等待耗时（毫秒） |
| `input_tokens` | `INTEGER` | 非负整数或 `NULL` | 服务端返回的输入 Token 数（`prompt_tokens`） |
| `output_tokens` | `INTEGER` | 非负整数或 `NULL` | 输出 Token 数（`max(0, total - prompt_tokens)` 或 `total`） |
| `cached_tokens` | `INTEGER` | 非负整数或 `NULL` | 服务端返回的 KV 前缀命中 Token 数 |
| `jev_used` | `INTEGER` | 布尔整数 `0`/`1` 或 `NULL` | 是否采用了 Jev 决策结果 |
| `jev_ms` | `INTEGER` | 非负整数或 `NULL` | Jev 决策真实耗时（毫秒） |
| `tests_passed` | `INTEGER` | 非负整数或 `NULL` | 通过测试数 |
| `tests_total` | `INTEGER` | 非负整数或 `NULL` | 总测试数 |
| `lines_changed` | `INTEGER` | 非负整数或 `NULL` | 变更代码行数 |
| `progress_detected` | `INTEGER` | 布尔整数 `0`/`1` 或 `NULL` | Progress Detector 是否检测到实质进展 |
| `high_end_ai` | `INTEGER` | 布尔整数 `0`/`1` 或 `NULL` | 是否属于高阶/远端 AI 调用（注：本地升级工单记 `0`，由 `escalations` 表计数防双算） |
| `cache_hit` | `INTEGER` | 布尔整数 `0`/`1` 或 `NULL` | 是否命中工程结果缓存 |
| `status` | `TEXT` | 脱敏文本，≤32 字符 | 任务或事件状态 |
| `error_type` | `TEXT` | 脱敏文本，≤64 字符 | 确定性错误分类或 `loop_guard` |

- **索引**：`idx_telemetry_ts(ts)`、`idx_telemetry_task(task_id)`、`idx_telemetry_project_ts(project, ts)`、`idx_telemetry_experiment(experiment)`。
- **数据清理（`telemetry.prune(db, keep_days=90, max_rows=50000)`）**：先删除 `ts < now_utc - keep_days` 的过期记录，若总行数仍超出 `max_rows` 则按 `(ts ASC, id ASC)` 淘汰最旧行。

### 2.2 `experiments` 表（6 列）

`id INTEGER PRIMARY KEY, name TEXT, kind TEXT, summary TEXT, payload TEXT, created TEXT`，索引 `idx_experiments_created(created)`。写入经 `save_experiment()` 自动清洗：`name` ≤120、`kind` ≤64、`summary` ≤300，`payload` 经 `sanitize_payload(..., strip_raw_text=True, max_str_len=1000)` 递归脱敏并剔除原文键。

---

## 3. 通用筛选条件与基础判定规则

调用 `compute_analytics(db, filters=..., context_windows=...)` 或 `GET /api/analytics` 时支持以下 6 个可选筛选条件（传 `all` 或空值表示不限制）：

| 筛选参数 | 作用范围与匹配逻辑 |
| :--- | :--- |
| `project` | 精确匹配 `tasks.project`、`telemetry_records.project`、`escalations.project`、`plans.project`、`plan_requests.project`、`artifact_cache.project`（`attempts` 通过关联 `task_id` 对应任务过滤）。 |
| `days` | 正整数（HTTP 接口校验 `0..3650`，`>0` 生效）；计算 `cutoff_dt = now_utc - timedelta(days=days)` 过滤各表 `created`/`ts`，并以 `cutoff_day` 过滤 `worker_usage.day`。 |
| `model` | 精确匹配 `tasks.model`、`attempts.model`、`telemetry_records.model`、`artifact_cache.model`。 |
| `kind` | 精确匹配任务类型（`plan`/`code`/`fix`/`review`/`docs`）。 |
| `strategy` | 精确匹配 `attempts.strategy` 与 `telemetry_records.strategy`，并据此限定 `tasks` 为曾使用该策略的 `task_id` 集合。 |
| `experiment` | 精确匹配 `telemetry_records.experiment` 与 `experiments.name`，并交集限定关联 `tasks` 与 `attempts`。 |

**本机回环 Worker 判定规则（`_is_local_worker`）**：
1. 优先读取 `configuration` 表中该 `worker` 的非密钥元数据 `url`，通过 `is_loopback_url(url)` 判定主机名是否为 `localhost` 或回环 IP（如 `127.0.0.1`、`::1`）；
2. 若该 `worker` 不在配置中，则回退判定 `worker == "local"` 或 `revision == "local"`。

---

## 4. 八大分析域精确指标计算口径

`compute_analytics()` 返回 JSON 顶层包含：`generated_at`、`filters`、`data_sources`、`definitions`（内置 17 项核心公式元定义 `METRIC_DEFINITIONS`）、8 大分析域、`experiments`（最近最多 20 条）与 `recommendations`（只读建议）。

### 域 1：`overview`（总览与高阶 AI 代理指标）

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `total_tasks` (`n`) / `lab_tasks` / `engineering_tasks` | `measured` | `tasks` | 筛选内总任务数、`lab=1` 数、`total_tasks - lab_tasks` | `0` |
| 状态计数（`passed`, `failed`, `review`, `queued`, `running`, `paused`, `escalated`, `escalated_paused`, `cancelled`, `decided`） | `measured` | `tasks` | 按 `status` 聚合；`escalated_paused = paused + escalated`；`decided = passed + failed` | `0` |
| `first_pass_rate` | `measured` | `tasks` (+ `attempts` / `telemetry_records`) | 根任务集 `fp_roots = {t \| parent IS NULL AND status IN ('passed','failed')}`；首次通过条件：`status='passed'` 且全表 `attempts` 计数 `<= 1` 且 `telemetry_records` 最大 `attempt_no <= 1`。公式：`round(first_pass_passed / first_pass_n, 4)` | `first_pass_n == 0` -> `None` |
| `final_pass_rate` | `measured` | `tasks` | `round(passed / (passed + failed), 4)`，分母 `final_pass_n = decided` | `decided == 0` -> `None` |
| `local_independent_rate` | `measured` | `tasks` + `configuration` | `round(local_passed / passed, 4)`，分子为本机回环 Worker 上 `status='passed'` 任务数，分母 `local_independent_n = passed` | `passed == 0` -> `None` |
| `total_local_runtime_ms` | `measured` | `tasks` | `sum(ms)`，仅纳入**本机回环 Worker**、**非 `cache_hit`** 且 `ms > 0` 的任务（样本数 `local_runtime_n`） | `0` |
| `high_end_ai_calls.value` | **`proxy`** | `tasks` + `escalations` + `telemetry_records` | `remote_worker_calls + escalation_total + tel_high_end_extra`：<br>• `remote_worker_calls`：非回环 Worker、`not cache_hit` 且（`status IN ('passed','failed','review')` 或 `ms > 0` 或 `tokens > 0`）的任务数<br>• `escalations`：筛选内 `escalations` 记录总数（表缺失时返回 `None`，求和按 0 计）<br>• `telemetry_flagged_calls`：`telemetry_records` 中 `high_end_ai=1` 且 `task_id` 未在 `remote_worker_calls` 计过的条数（`engine.py` 在本地升级事件写入 `high_end_ai=0`，杜绝与 `escalations` 双重计数） | 无调用时为 `0`；显式标记 `proxy_metric: true`（**不含宿主侧外部手工提问**） |

### 域 2：`models`（分模型能力表）

按 `(model, revision, worker)` 分组并按 `(-n, model, worker)` 排序，返回 `items[]`：

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `first_pass_rate` / `final_pass_rate` | `measured` | `tasks` (+ `attempts`) | 与域 1 同口径，在各 `(model, revision, worker)` 组内计算 | 分母为 0 -> `None` |
| `avg_ms` | `measured` | `tasks` | 非 `cache_hit` 且 `ms > 0` 样本的算术平均 `round(sum(ms)/len, 1)`，样本数 `latency_n` | `latency_n == 0` -> `None` |
| `total_tokens` | `measured` | `tasks` | 非 `cache_hit` 且 `tokens > 0` 的累加和 | `0` |
| `avg_tokens_per_sec` | `measured` | `tasks` | **总量加权吞吐**：`round(sum(tokens) / (sum(ms) / 1000.0), 2)`，仅纳入非 `cache_hit` 且 `ms > 0 AND tokens > 0` 样本（样本数 `throughput_n`） | `throughput_n == 0` -> `None` |
| `context_window` | `measured` | 运行时探测 / `configuration` | 优先级：`context_windows[worker]` -> `context_windows[model]` -> `configuration.limits[worker].context_limit`（需 `>0`） | 均未知 -> `None` |
| `avg_context_utilization` | `measured` | `tasks` + `telemetry_records` + 窗口 | 仅在 `context_window` 已知时，取非 `cache_hit` 任务的 `prompt_tokens`（缺失则回退 `telemetry_records.input_tokens`，均需 `>0`），计算 `round(avg(pt / context_window), 4)`，样本数 `context_utilization_n` | 窗口未知或样本为 0 -> `None` |

### 域 3：`granularity`（任务粒度通过率分布）

按单个任务的输入总字符数 `chars = len(prompt) + len(context)` 划分 4 个固定桶（`GRANULARITY_BUCKETS`）：

| 桶标签 | 字符区间 | 输出字段 |
| :--- | :--- | :--- |
| `<1K` | `0 ~ 999` | 全量：`n`, `passed`, `failed`, `decided_n`, `pass_rate`, `avg_ms`（排除 `cache_hit`）, `latency_n`, `avg_chars` |
| `1K-4K` | `1000 ~ 3999` | 本机子集（`_is_local_worker`）：`local_n`, `local_passed`, `local_decided_n`, `local_pass_rate`, `local_avg_ms`, `local_latency_n` |
| `4K-12K` | `4000 ~ 12000` | 同上 |
| `>12K` | `>= 12001` | 同上 |

- **`best_local_bucket`**（`measured`）：仅从满足 `local_decided_n >= 3` 且 `local_pass_rate is not None` 的桶中，按 `(local_pass_rate DESC, local_avg_ms ASC)` 选出最优粒度桶；无达标桶时返回 `None`。

### 域 4：`planning`（规划、缓冲健康与拆分深度）

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `plan_count` / `active_plans` / `planned_tasks_total` | `measured` | `plans` | 筛选内规划总数、`status='active'` 数、`sum(total_tasks)` | `plans` 表不存在 -> `None` |
| `open_plan_requests` | `measured` | `plan_requests` | `status='open'` 的滚动补料请求数 | `plan_requests` 表不存在 -> `None` |
| `ready_buffer` / `blocked_tasks` | `measured` | `tasks` | 遍历 `status='queued'` 任务：若 `depends_on` 非空且存在非 `passed` 前置依赖则计 `blocked_tasks`，否则计 `ready_buffer`；`queued_n = ready_buffer + blocked_tasks` | `0` |
| `pre_analyzed_ready` | `measured` | `tasks` | `status='queued'` 且 `planned != ''` 的已预分析任务数 | `0` |
| `subtask_count` / `max_split_depth` / `avg_split_depth` | `measured` | `tasks` (`parent` 链) | 环安全沿 `parent` 追溯深度：`subtask_count` 为 `depth > 0` 数量；`max_split_depth` 为最大深度；`avg_split_depth` 仅对 `depth > 0` 子任务求均值（保留 2 位小数） | 无任务时 `max=None`；无子任务时 `avg=None` |
| `paused_count` / `invalidated_count` | `measured` | `tasks` | `status='paused'` 总数；其中 `reason + error`（小写）含 `架构`/`基线`/`变更`/`失效`/`invalidat` 任一关键词者计入 `invalidated_count` | `0` |

### 域 5：`scheduling_jev`（调度模式、Jev 延迟与队列等待）

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `modes.{rules,sync,async}` | `measured` | `tasks` | 按 `tasks.mode` 分别统计 `n`, `passed`, `failed`, `decided_n`, `pass_rate`, `avg_ms`（排除 `cache_hit`）, `latency_n` | 分母或样本为 0 -> `None` |
| `jev_used_count` / `jev_fallback_count` / `jev_fallback_rate` | `measured` | `tasks.reason` + `telemetry_records` | ① 解析 `tasks.reason`：含「回退 Python」计入 `jev_fallback_count`（并细分 7 类 `fallback_reasons`：预分析未就绪 / 决策超时 / 置信度不足 / 决策接口异常 / 熔断或忙 / 配置不可用 / 其他回退）；否则匹配正则 `(?:预分析\|同步分类)\s+(\d+)\s*ms` 计入 `jev_used_count`。<br>② 合并未重复 `task_id` 的 `telemetry_records.jev_used=1`。<br>③ `jev_decision_n = jev_used_count + jev_fallback_count`，`jev_fallback_rate = round(jev_fallback_count / jev_decision_n, 4)`。 | `jev_decision_n == 0` -> `None` |
| `jev_avg_ms` (`jev_latency_n`) | `measured` | `tasks.reason` + `telemetry_records` | 取正则提取的 Jev 耗时毫秒数（**熔断/忙短路导致的 `0ms` 回退不计入样本**）+ 未重叠 `telemetry_records.jev_ms >= 0` 的算术平均（保留 1 位小数） | `jev_latency_n == 0` -> `None` |
| `cache_reorders` | `measured` | `tasks.reason` | 包含「缓存亲和调度」的任务计数 | `0` |
| `queue_wait_ms.{avg_ms,max_ms,n}` | `measured` | `telemetry_records` | 仅统计真实采集的 `queue_wait_ms >= 0` 样本；**不用 `updated - created` 估算** | 无采样 -> `avg_ms: None, max_ms: None, note: "尚无队列等待耗时采样"` |

### 域 6：`solver`（多策略求解、Loop Guard 与升级率）

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `total_attempts` / `by_strategy[]` | `measured` | `attempts` | 按 `strategy` 分组：`succeeded` 计 `status IN ('passed','succeeded','ok')`，`failed` 计 `status IN ('failed','error','timeout','loop_guard','escalated')`，`success_rate = round(succeeded / (succeeded + failed), 4)`，`avg_ms`（`ms > 0`），`total_tokens` | `attempts` 表不存在 -> `total_attempts: None, by_strategy: []` |
| `avg_attempts_per_solved_task` | `measured` | `attempts` + `tasks` | 对每个已解决任务（`tasks.status='passed'` 或含成功 attempt），取 `max(len(attempts_of_tid), max(attempt_no))`，在全部 `solved_tasks_n` 上求均值（保留 2 位小数） | `solved_tasks_n == 0` 或无 `attempts` 表 -> `None` |
| `loop_guard_triggers` | `measured` | `events` + `attempts` + `telemetry_records` | 跨三表按 `task_id` 去重统计：`events.event_type` 含 `"loop"` -> 补 `attempts`（`status` 或 `error_type` 为 `"loop_guard"`）-> 补 `telemetry_records`（`event_type` 或 `error_type` 为 `"loop_guard"`） | 三表均不存在 -> `None` |
| `escalation_count` / `open_escalations` / `resolved_escalations` / `escalation_rate` | `measured` | `escalations` + `tasks` | `escalated_tids` = 筛选范围内出现在 `escalations.task_ids` 或 `tasks.status='escalated'` 的去重任务 ID 集合；`escalation_rate = round(min(1.0, (len(escalated_tids) or len(escalations)) / total_tasks), 4)` | `escalations` 表不存在或 `total_tasks == 0` -> `None` |
| `error_breakdown` | `measured` | `attempts`（回退 `telemetry_records`） | 按非空 `error_type` 计数字典 | `{}` |

### 域 7：`caching`（三层缓存严格分离）

| 缓存层 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| **`kv_prefix_cache`** | `measured` | `tasks` + `telemetry_records` | 仅纳入**非 `cache_hit`**、且服务端真实返回 `prompt_tokens > 0` 及 `0 <= cached_tokens <= prompt_tokens` 的样本（`tasks` 优先，再按 `task_id` 去重补充 `telemetry_records.input_tokens`/`cached_tokens`）。公式：`hit_rate = round(sum(cached_tokens) / sum(prompt_tokens), 4)`；附 `n`、`samples_with_hits`（`cached_tokens > 0` 次数） | `n == 0` -> `hit_rate: None, note: "尚无服务端 KV Prefix Cache 采样"` |
| **`decision_cache_hits`** | `measured` | `tasks.reason` | `exact_hits`（含「已验收分类缓存」）+ `similarity_hits`（含「相似任务决策缓存」）= `hits`；`hit_rate = round(hits / total_tasks, 4)` | `total_tasks == 0` -> `hit_rate: None` |
| **`artifact_cache_hits`** | `measured` | `tasks` + `artifact_cache` | `hits` = 满足 `cache_hit=1` 或 `reason` 含「工程结果缓存」的任务数；`hit_rate = round(hits / total_tasks, 4)`；另提供 `artifact_cache` 表当前有效条数 `stored_count` 与表累计命中和 `table_hits_sum` | `total_tasks == 0` -> `hit_rate: None`；表缺失 -> `stored_count: None` |

### 域 8：`cost_and_budget`（Token 分布、日预算与显式未接入指标）

| 指标字段 | 类别 | 数据来源 | 精确计算公式 / 规则 | 不可测 / 空样本取值 |
| :--- | :---: | :--- | :--- | :--- |
| `local_tokens` / `remote_tokens` / `total_tokens` | `measured` | `tasks` + `configuration` | 仅统计非 `cache_hit` 任务，按 `_is_local_worker` 分别汇总 `tokens` 与任务数（`local_tasks_n`, `remote_tasks_n`） | `0` |
| `local_token_share` | `measured` | `tasks` | `round(local_tokens / total_tokens, 4)` | `total_tokens == 0` -> `None` |
| `today_worker_usage[]` | `measured` | `worker_usage` + `configuration` | 按 UTC 当日 `today_utc()` 读取每 Worker `tokens`、`calls`、`daily_budget`；`budget_utilization = round(tokens / daily_budget, 4)` | `daily_budget == 0` -> `budget_utilization: None` |
| `period_worker_usage[]` | `measured` | `worker_usage` | 按筛选时间窗口（`day >= cutoff_day`）汇总各 Worker 的 `tokens` 与 `calls` | `[]` |
| **`api_cost_usd`** | **`unavailable`** | 无 | 固定 `None`，附 `api_cost_note: "未配置单价，不估算"` | 恒为 `None` |
| **`power_kwh`** | **`unavailable`** | 无 | 固定 `None`，附 `power_kwh_note: "本机未接入功耗传感器"` | 恒为 `None` |

---

## 5. 只读优化建议引擎（`generate_recommendations`）

所有建议均强制携带 `read_only: true`、`sample_count` 与 `caveat`，**绝不自动修改数据库或配置**：

| 建议 ID | 级别 | 触发门槛（样本守卫 + 阈值） |
| :--- | :---: | :--- |
| `budget_near_limit_<worker>` | `warning` | 即时告警：单 Worker `daily_budget > 0` 且今日 `budget_utilization >= 0.80` |
| `planning_queue_blocked` | `warning` | 即时告警：`blocked_tasks > 0` 且 `ready_buffer == 0` |
| `insufficient_samples` | `info` | **统计总守卫**：`overview.decided < 5` 时直接返回该提示并终止其余统计建议 |
| `granularity_split_large` | `action` | `>12K` 桶与任一较小桶均 `local_decided_n >= 3`，且本机通过率差 `>= 0.15` |
| `jev_high_fallback` | `warning` | `jev_decision_n >= 3` 且 `jev_fallback_rate >= 0.40` |
| `jev_high_latency` | `info` | 未触发高回退时，`jev_latency_n >= 3` 且 `jev_avg_ms >= 3500` |
| `kv_prefix_cache_low` | `info` | `kv_prefix_cache.n >= 4` 且 `hit_rate < 0.25` |
| `solver_loop_guard_frequent` | `warning` | `loop_guard_triggers >= 2` |
| `solver_high_escalation` | `warning` | `escalation_n >= 5` 且 `escalation_rate >= 0.30` |
| `solver_strategy_contrast` | `info` | 至少 2 个策略满足 `decided_n >= 3` 且最高与最低成功率差 `>= 0.25` |
| `model_context_pressure_*` | `warning` | 单模型 `context_utilization_n >= 3` 且 `avg_context_utilization >= 0.80` |
| `model_low_pass_*` | `warning` | 单模型 `decided_n >= 5` 且 `final_pass_rate < 0.50` |
| `healthy_baseline` | `info` | 达到样本门槛且未命中任何异常/调优项时的平稳提示 |

---

## 6. 隐私脱敏规则（Privacy Redaction）

遥测落库（`sanitize_record`）、实验快照（`save_experiment`）与文件导出（`export_records`）执行三层脱敏防线：

1. **严格白名单裁剪**：`telemetry_records` 仅接受 28 个 `TELEMETRY_COLUMNS`，所有额外键自动丢弃；导出任务元数据（`_sanitize_task_export`）仅保留 `prompt_chars`、`context_chars`、`output_chars` 长度数值，**永不导出 `prompt`/`output`/`context`/`evidence` 正文**。
2. **递归键名过滤（`sanitize_payload`，最大递归深度 8 层）**：
   - **密钥键替换为 `"[REDACTED]"`**：精确匹配 `api_key`, `apikey`, `secret`, `key`, `password`, `passwd`, `authorization`, `bearer`, `access_token`, `refresh_token`, `private_key`, `client_secret`, `credential`, `credentials`, `cookie`，或键名包含 `api_key` / `apikey` / `secret` / `password` / `passwd` / `private_key`。
   - **原始正文键直接移除**（`strip_raw_text=True`）：`prompt`, `raw_prompt`, `system_prompt`, `output`, `raw_output`, `context`, `messages`, `evidence`。
3. **9 条正则凭据擦除（`redact_text` / `_SECRET_PATTERNS`）**：
   - `Bearer <8+字符>` -> `Bearer [REDACTED]`
   - `sk-(proj-|ant-|live-|test-)?<12+字符>` -> `[REDACTED_KEY]`
   - GitHub Token（`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_` + 16+ 字符，`github_pat_` + 20+ 字符）-> `[REDACTED_KEY]`
   - Google API Key（`AIza` + 20+ 字符）、AWS Access Key（`AKIA` + 16 字符）、Slack Token（`xox[baprs]-` + 10+ 字符）-> `[REDACTED_KEY]`
   - 键值串 `api_key|secret|password|passwd|access_token|authorization` 后接 `:`/`=` -> 值替换为 `[REDACTED]`
   - URL 内嵌凭据 `http(s)://user:pass@host` -> `http(s)://[REDACTED]@host`
   - 同步折叠 `\r`/`\n` 与多余空白，并截断超长文本（如导出时 `title` ≤120、`reason` ≤160、`error` ≤120、`summary` ≤120）。

---

## 7. JSON / CSV 导出格式规范

通过 `GET /api/analytics/export?format=json|csv&...` 或 `python synapse.py analytics --export json|csv --out <路径>` 触发，HTTP 响应头自动附带 `Content-Disposition: attachment; filename="synapse-telemetry-<UTC_YYYYMMDDTHHMMSSZ>.<ext>"`。

### 7.1 JSON 格式（`application/json; charset=utf-8`）

```json
{
  "exported_at": "2026-12-28T22:00:00.000+00:00",
  "privacy_notice": "已脱敏导出：不包含 API Key、密钥及完整 prompt/output/context 原文",
  "analytics": { "generated_at": "...", "definitions": {}, "overview": {}, "models": {}, "granularity": {}, "planning": {}, "scheduling_jev": {}, "solver": {}, "caching": {}, "cost_and_budget": {}, "experiments": [], "recommendations": [] },
  "tasks": [ { "id": 1, "project": "...", "prompt_chars": 120, "context_chars": 0, "output_chars": 340 } ],
  "attempts": [ { "id": 1, "task_id": 1, "attempt_no": 1, "strategy": "direct", "error_type": "" } ],
  "telemetry_records": [ "...最近最多 5000 条已清洗遥测记录..." ]
}
```

### 7.2 CSV 格式（`text/csv; charset=utf-8`，带 UTF-8 BOM `\ufeff`）

严格遵循 RFC-4180（`csv.writer(..., dialect="excel", lineterminator="\r\n")`），前置 UTF-8 BOM 确保 Windows Excel 直接打开中文不乱码。固定 **25 列**（`_CSV_FIELDS`）：

```text
record_type,id,task_id,parent_id,attempt_no,created,project,title,kind,mode,worker,model,revision,strategy,status,ms,tokens,prompt_tokens,cached_tokens,cache_hit,prompt_chars,context_chars,output_chars,error_type,reason
```

- **行类型语义**：
  - `record_type = "task"`：脱敏任务元数据行（`error_type` 列填充脱敏截断后的 `error` 摘要）。
  - `record_type = "attempt"`：Solver 尝试明细行（`title` 列填充脱敏截断后的 `summary`，`error_type` 列为确定性错误分类）。
  - `record_type = "telemetry"`：仅当筛选范围内既无 `tasks` 又无 `attempts` 但存在 `telemetry_records` 时作为回退输出，确保纯遥测记录仍可完整导出。

---

## 8. Dashboard「数据分析」与 CLI 使用指南

### 8.1 Web 控制台「数据分析」视图（`http://127.0.0.1:8787/`）

点击左侧导航栏 **「数据分析」** 进入分析面板（页面结构定义于 `web/index.html` `#view-analytics`，对接本机 `/api/analytics`、`/api/analytics/export`、`/api/escalations` 与 `/api/events` 接口）：

1. **顶部筛选与导出栏**：
   - 支持按 **项目**、**时间窗口（全部 / 近 7 天 / 近 30 天 / 近 90 天）**、**模型**、**任务类型（plan/code/fix/review/docs）** 联动筛选，并可一键 **「重置」**。
   - 点击 **「导出 JSON」** 或 **「导出 CSV」** 直接下载当前筛选条件下的脱敏报表（`Content-Disposition` 附件下载）。
   - 顶部元信息条声明口径承诺：未采集或未配置项显式标为「未接入」，不虚构数据。
2. **8 维观测卡片区**：
   - **顶部 KPI 条**：首通率、终通率、本机独立解决率、本机累计运行时间与高阶 AI 调用次数（代理指标标注）。
   - **模型能力表**：按模型与 Worker 展示样本量、首/终通率、平均耗时、吞吐（tok/s）与上下文占用率。
   - **任务粒度通过率分布 & 三层缓存分离统计**：按 `<1K` / `1K-4K` / `4K-12K` / `>12K` 对比粒度表现（标注最优本机粒度桶），并独立呈现 KV 前缀缓存、决策缓存、工程结果缓存三项真实命中率。
   - **Jev 与调度统计 & Solver 策略成功率**：对比 `rules` / `sync` / `async` 模式，查看 Jev 均耗与回退原因分布，以及 Solver 各策略成功率、Loop Guard 触发次数与错误分类。
   - **规划缓冲与成本预算 & 只读优化建议**：查看就绪/阻塞缓冲数、本机与云端 Token 占比、明确标为 `None` 的未接入指标（`api_cost_usd` / `power_kwh`），以及带样本数与免责说明的只读诊断建议。
3. **高阶 AI 求助队列 & 实时事件日志**：
   - **高端 AI 求助队列**：支持按 `all` / `open` / `resolved` 筛选，按解除下游阻塞任务数（`unblocks_count`）降序排列，可查看聚类求助报告并直接提交处理结论（可选恢复任务入队）。
   - **实时事件日志**：展示最近 50 条控制器求解、验收、升级、租约拦截与调度事件，支持按 `all` / `info` / `warn` / `error` 过滤。

### 8.2 CLI 常用命令示例

```powershell
# 查看当前全局 8 维实测指标与只读建议（JSON）
python synapse.py analytics

# 按项目与近 30 天窗口筛选特定模型指标
python synapse.py analytics --project Synapse --days 30 --model MODEL_ID

# 按 Solver 策略或实验标签筛选，并导出脱敏 CSV（Excel 友好 UTF-8 BOM）
python synapse.py analytics --strategy debug_loop --export csv --out reports/solver_debug.csv

# 导出完整脱敏 JSON 快照（含 8 维分析、任务元数据、尝试明细与遥测记录）
python synapse.py analytics --days 7 --export json --out reports/weekly_metrics.json

# 查看并处理高阶 AI 升级求助工单
python synapse.py escalations list --status open
python synapse.py escalations resolve 1 --resolution "已明确空值契约，请按 direct 重试" --resume-tasks
```
