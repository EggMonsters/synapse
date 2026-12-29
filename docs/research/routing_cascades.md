# 路由与级联技术调研：RouteLLM、FrugalGPT 与 Synapse 混合调度对照

> 本文为 `docs/RESEARCH_AUDIT.md` 的专项技术简报，聚焦 **前向偏好路由（Preference-Trained Routing）** 与 **后向验证级联（Verification Cascades）** 的成本-质量 Pareto 前沿，直接对照 Synapse V2.1 现有源码并给出无侵入式可插拔 Router 实验槽位设计。

## 核验文献与开源基线

| 项目 | 论文与精确标识 | 作者与发表 | 开源仓库 | 许可证 |
| :--- | :--- | :--- | :--- | :--- |
| **RouteLLM** | *RouteLLM: Learning to Route LLMs with Preference Data* ([arXiv:2406.18665](https://arxiv.org/abs/2406.18665)) | Isaac Ong, Amjad Almahairi, Vincent Wu, Wei-Lin Chiang, Tianhao Wu, Joseph E. Gonzalez, M. Waleed Kadous, Ion Stoica（2024 预印本，**ICLR 2025**） | [lm-sys/RouteLLM](https://github.com/lm-sys/RouteLLM) | **Apache-2.0**（含部分外部权重/API 约束，见第 5 节） |
| **FrugalGPT** | *FrugalGPT: How to Use Large Language Models While Reducing Cost and Improving Performance* ([arXiv:2305.05176](https://arxiv.org/abs/2305.05176)) | Lingjiao Chen, Matei Zaharia, James Zou（2023 预印本，**TMLR 2024**） | [stanford-futuredata/FrugalGPT](https://github.com/stanford-futuredata/FrugalGPT) | **Apache-2.0** |

---

## 1. 核心技术解构：RouteLLM 与 FrugalGPT

### 1.1 RouteLLM：基于人类偏好数据的前向二元路由

RouteLLM 将推理降本建模为**生成前二元路由**：给定输入 prompt $q$，路由函数 $R(q) \in [0, 1]$ 预测强模型 $M_{\text{strong}}$ 胜过弱模型 $M_{\text{weak}}$ 的胜率；当 $R(q) \ge \tau$（成本阈值）时发往强模型，否则发往弱模型。工程上提供 OpenAI 兼容代理层 `routellm.controller.Controller`（通过 `model="router-<type>-<threshold>"` 透明接入）及基于目标强模型调用占比的阈值校准 CLI。

- **训练数据与层级聚簇**：基于约 80,000 条 LMSYS Chatbot Arena 盲测对战（过滤短样本并划分 5,000 验证集后约 65,000 条覆盖 64 个模型的成对偏好，支持 GPT-4 裁判增强数据），按 Elo 评分将模型聚类为强/弱层级以缓解稀疏对比。
- **四类内置路由器对比**：

| 路由器 | 范式与核心机理 | 推理开销与依赖 | 论文与工程特征 |
| :--- | :--- | :--- | :--- |
| **`mf`（Matrix Factorization）** | 参数化双线性协同过滤：学习模型嵌入与查询嵌入投影，通过 Bradley-Terry 胜率交叉熵训练 | 检索 $O(1)$；默认依赖 OpenAI `text-embedding-3-small` API（引入外部网络延迟与隐私外泄风险） | **生产默认首选**：跨基准 Pareto 前沿最稳健，吞吐扩展性好 |
| **`sw_ranking`（Similarity-Weighted）** | 非参数相似度加权 Bradley-Terry/Elo：检索历史相似 prompt 实时加权求解胜率 | 需对历史语料计算相似度，高并发下延迟与内存随历史规模线性增长；同样依赖外部 embedding | 零梯度训练、易增量加数据，但线上扩展性弱于 `mf` |
| **`bert`** | 微调 `BERT-base`（~110M）序列分类头直接输出强模型胜率 | 本地前向推理，无外部 API 依赖；但存在 CPU/GPU 算力开销与 512-token 输入截断上限 | 适合短 prompt 离线场景，长代码上下文易截断失真 |
| **`causal_llm`** | 微调自回归小模型（如 Llama-3-8B）以 next-token 概率输出路由决策 | 显存与推理延迟最高，单机资源受限时几乎等同额外常驻一个 LLM | 仅在强模型极贵且本地空闲显存充裕时有意义 |

- **Pareto 前沿指标与实证结果**：论文定义 **CPT**（Call-Performance Threshold，达到目标性能所需的最小强模型调用比例）与 **APGR**（Average Performance Gap Recovered，不同成本预算下回收弱→强性能差距的均值）。在 `GPT-4-1106-Preview` vs `Mixtral-8x7B` 组合下总体降本 **>2×**；保持约 **95% GPT-4 质量**时，开放对话 **MT-Bench** 降本 **>85%**，知识问答 **MMLU** 降本 **>45%**，数学推理 **GSM8K** 降本 **>35%**——任务对多步推理越敏感，前向预测越难提前将请求安全分流至弱模型。

### 1.2 FrugalGPT：三支柱降本与后向验证级联

FrugalGPT 针对异构商用 LLM API 定价相差数个数量级的现实，提出三类协同策略：

1. **Prompt Adaptation（提示词适配）**：通过 Prompt Selection 裁剪冗余 few-shot 示例，以及 Query Concatenation 将多个查询合并以摊薄共享前缀输入 token 成本。
2. **LLM Approximation（模型近似）**：通过 Completion Cache 复用历史相同/相似请求输出，以及 Model Fine-Tuning 用强模型输出蒸馏微调廉价小模型。
3. **LLM Cascade（模型级联，核心机制）**：按成本从低到高串联多级模型链 $M_1 \to M_2 \to \dots \to M_k$。每次调用弱模型生成候选答案 $a_i$ 后，由轻量**生成打分函数**（论文案例采用微调 **DistilBERT** 回归器）评估 $(q, a_i)$ 可信度：若得分 $\ge \tau_i$ 立即早停返回，否则升级至下一级更强模型；并离线优化模型排列顺序与各级阈值 $\tau_i$。

在 **HEADLINES**（财经新闻）、**OVERRULING**（法律判例）与 **COQA**（对话问答）等基准上，FrugalGPT 可在匹配 GPT-4 准确率的前提下实现**最高 98% 成本削减**，或在同等预算下将准确率**提升最高 4%**。

---

## 2. 路由 vs 级联与成本-质量 Pareto 前沿

在软件工程（SE）任务与本地优先部署下，前向路由与后向级联呈现高度互补的物理边界：

| 维度 | RouteLLM（前向偏好路由） | FrugalGPT（概率打分级联） | Synapse V2.1（确定性验证本地级联） |
| :--- | :--- | :--- | :--- |
| **决策时机** | **生成前**（仅见 prompt $q$） | **生成后**（见 $q$ 与弱模型输出 $a_i$） | **双阶段**：生成前分类/选池 + 生成后验证升级 |
| **质量判据** | 偏好统计模型预测胜率 $R(q)$ | DistilBERT 概率打分器（有域偏移噪声） | **确定性工程 Oracle**：AST 语法、写契约、单测/验收门禁 |
| **失败代价** | 误判发往弱模型直接交付劣质结果；无法自检 | 升级时叠加弱模型串行延迟与双倍 API 费 | 本机边际 API 费 ≈ 0；仅消耗本机算力与墙钟时间 |
| **Pareto 旋钮** | 连续阈值 $\tau \in [0, 1]$ 平滑滑动 | 模型链拓扑 + 分层置信阈值 $\{\tau_i\}$ | `strategy_mode`（`LOCAL_FIRST`/`BALANCED`/`FAST`）+ `max_local_attempts` |
| **SE 代码适配度** | **偏弱**：Chatbot Arena 偏重开放聊天，难以感知仓库依赖/隐含断言 | **中等**：DistilBERT 无法替代编译器与单测执行 | **极强**：可验证错误驱动策略切换与最小上下文求助 |

**核心 Pareto 洞察**：
- **为何纯 RouteLLM 不足以覆盖工程场景**：在 `GSM8K` 上前向路由节流幅度已从 MT-Bench 的 >85% 骤降至 >35%，而真实代码任务的通过与否高度依赖边界条件、类型签名与回归测试，仅看 prompt 文本难以精确区分“本地小模型一次能过”与“需要高阶模型”。
- **为何本地工程场景中“确定性级联”主导 Pareto 下界**：当本地模型（如 `neutrino-2`）具备零 API 边际成本，且 `quality_gates.py` 能以毫秒至秒级确定性判别通过/失败时，**先本地尝试 + 失败定向切换策略 + 循环保护早停升级**本质上实现了无假阳性（Zero False-Positive）的 FrugalGPT 级联。
- **混合前沿最优解**：在 `BALANCED`/`FAST` 或异构多 Worker 池下，将**前向轻量路由**（提前拦截明显超上下文、高风险跨模块或历史低胜率任务，避免浪费数分钟本地重试墙钟时间）与**后向确定性级联**结合，才能同时逼近成本与延迟的双重 Pareto 前沿。

---

## 3. 与 Synapse V2.1 现有代码的逐模块对照

逐一核对 Synapse V2.1 实际实现，可以清晰看到其已原生具备 FrugalGPT 三支柱的工程化演进形态，同时暴露出三处可实验化增强的接口缺口：

| Synapse 模块 | 实际机制（已核对源码） | 与 RouteLLM / FrugalGPT 对照及缺口 |
| :--- | :--- | :--- |
| **`scheduler.py` + `models.py`** | `Scheduler` 后台 `async` 预分析后续 `lookahead=4` 个任务（超时 5s、置信度 `<0.55` 回退、连续 3 次失败熔断 60s），通过 Jev `/v1/systemone` 或 `models.rule_kind` 判别 5 类 `kind`；`models.route()` 用 Laplace 平滑 `(passed+1)/(total+2) - min(avg_ms/300000, 0.15)` 路由 `reasoning_effort` | 已实现任务类型与推理强度的轻量混合路由，但**不负责强/弱 Worker 路由**；决策模式仅支持 `rules`/`sync`/`async`，缺少可插拔外部/学习型 Router 实验槽位 |
| **`engine.py`** | `_select_worker_for_task()` 在 `pool` 模式下先施加硬约束（`local_only_projects`、`high_end_daily_budget`、单 Worker `daily_budget`/并发/冷却），再用固定启发式权重打分（上下文适配 `+50/-100`、`LOCAL_FIRST` 本地 `+80`、`FAST` 高端 `+60`、缓存亲和 `×0.4`、历史通过率 `×20`）；`claim()` 用 `fencing_token` 与读写冲突锁防并发踩踏 | 隐私与预算护栏极其扎实，**绝不可被学习型路由器绕过**；但启发式权重硬编码在 `_select_worker_for_task` 内，无法按连续阈值 $\tau$ 扫描成本-质量 Pareto 曲线 |
| **`solver.py`** | 3 种策略模式（`LOCAL_FIRST` 最多 5 次且禁止自动远端回退、`BALANCED` 3 次、`FAST` 1 次）、9 种 `STRATEGIES`、6 级 `ESCALATION_LADDER`、11 类 `classify_error`、Loop Guard（同策略+错误哈希、重复输出哈希、连续 2 轮无进展）及按指纹聚合的最小上下文 `escalations` 求助单 | 实质为**本机内策略级联 + 早停升级架构师/高阶模型**，比 FrugalGPT 更省外网调用；但策略升级与远端 Worker 切换尚未通过统一成本阈值联动 |
| **`quality_gates.py` + `workspace_iso.py`** | `run_l1_gate`（Python AST 语法 + `write_files` 写契约 + `DEFAULT_PROTECTED_TESTS` 受保护测试守卫）与 `run_test_gate`（L2–L5 在独立 `git worktree` 中 `shell=False` 执行 `unittest`/`pytest` 并解析通过数与错误类型） | 充当 FrugalGPT 级联中的**确定性零噪声打分器**，完全规避 DistilBERT 概率误判，直接为离线路由器提供高质量真值标签（ground truth） |
| **`cache_manager.py`** | `lookup_artifact`（SHA-256 内容寻址、7 天 TTL、只读 `plan`/`review`/`docs` 产物缓存）、`lookup_decision_cache`（精确 + 风险守卫 `scope_profile` + Dice `>=0.70` 相似决策缓存）、`compose_messages`（稳态分层 KV 前缀缓存）与 `select_next_task`（缓存亲和重排 + `max_skips=3` 防饥饿） | 对应并超越 FrugalGPT 的 **Completion Cache** 与 **Query Concatenation**（用前缀缓存亲和调度替代易污染语义的查询拼接） |
| **`context_assembler.py`** | `assemble_files`（AST 函数/类签名与骨架精准切片 + SHA-256 `_PARSE_CACHE` 上限 128）、`fit_to_context_window`（优先收缩输出 `cap` 保持 system 前缀 100% 字节一致，最后才压缩动态用户上下文） | 面向代码仓库的精准 **Prompt Adaptation**，同时天然保护 KV Prefix Cache 命中率 |

---

## 4. 在 Python + Jev 混合调度旁增加可插拔 Router 实验槽位

为保持 Synapse **纯 Python 3.12 标准库 + SQLite** 的零重依赖内核，并严格兼容现有 `compare.py` 与 `telemetry.py` 实验体系，建议按“**硬护栏前置 + 非阻塞打分协议 + 离线影子校准**”三原则新增轻量可插拔 Router 实验槽位：

### 4.1 最小协议与无侵入挂接点

1. **独立协议模块（建议未来新增 `router_slot.py`，不侵入 `engine.py` 事务）**：
   ```python
   # 纯 stdlib 协议：所有实验路由器实现统一签名，超时/异常自动降级回 heuristic_v2
   # score_task(task: dict, admissible_workers: list[dict], context: dict) -> dict:
   #   return {
   #       "worker_id": str,          # 必须属于 admissible_workers
   #       "effort": str | None,      # 可选覆盖 models.route() 的建议强度
   #       "score": float,            # 预测强模型需求度 / 本地失败风险 [0.0, 1.0]
   #       "threshold": float,        # 本次生效的成本阈值 τ
   #       "policy": str,             # 路由器标识（如 heuristic_v2 / local_mf / sidecar）
   #       "shadow_only": bool,       # True 时仅记录遥测，不改变实际派发
   #       "reason": str,             # 写入 tasks.reason 供审阅
   #   }
   ```
2. **不可绕过的硬护栏包裹层（`engine.py._select_worker_for_task`）**：
   - 第一步保持现有硬过滤不变：先剔除违反 `local_only_projects`、`high_end_daily_budget`、单 Worker `daily_budget`、`enabled`、`concurrency`、`worker_until` 冷却、以及 `preferred_worker` 锁定的候选池，得到 `admissible_workers`。
   - 第二步仅当 `pool_mode == "pool"` 且 `len(admissible_workers) > 1` 时调用已注册 Router 槽位；若返回 `worker_id` 不在合法集合内、抛异常或超时，**立即回退现行启发式打分**并计入独立熔断器（复用 `scheduler.py` 的 3 次失败熔断 60s 模式）。
3. **非阻塞异步预打分（复用 `scheduler.py` 预分析线程）**：
   - 与 Jev 分类共享 `Scheduler.run()` 预分析通道（绝对不在 SQLite 写锁内做任何模型或 HTTP I/O），将外部 sidecar 路由延迟隐藏在排队等待期；若任务被抢占时预打分未完成，零等待直接回退本地规则。
4. **配置与遥测闭环（`providers.py` + `telemetry.py` + `compare.py`）**：
   - 在 `configuration` 表新增可选实验键：`router_policy`（默认 `"heuristic_v2"`）、`router_threshold`（`0.0–1.0`）、`router_shadow`（默认 `true`）。
   - 借助 `telemetry.py` 既有 `experiment` 字段记录策略名与阈值（如 `router:local_mf:t=0.45`），自动汇总 `final_pass_rate`、`local_independent_rate`、`high_end_ai_calls` 与 `total_local_runtime_ms`，在离线 Alpha 研究包中直接绘制 **强模型/高阶调用率 vs 最终通过率（CPT/Pareto 前沿）**。

### 4.2 四类可插拔实验策略（用于公平对比）

| 实验槽位策略 | 实现方式与依赖 | 适用模式与研究问题 |
| :--- | :--- | :--- |
| **`heuristic_v2`（基线）** | 封装现有 `_select_worker_for_task` + Jev/Python 规则 + Laplace `models.route` | 作为对照组，建立现有 Python + Jev 调度基准 |
| **`cascade_verifier`** | FrugalGPT 确定性级联：始终先派发本机 Worker，仅在 L1/L2 门禁失败或 `solver.py` 触发 Loop Guard 后按 `max_local_attempts ∈ {1,2,3,5}` 升级远端池 | 量化“本机重试次数 vs 墙钟延迟 vs 远端调用率”的确定性级联 Pareto 曲线 |
| **`local_mf_offline`** | 借鉴 RouteLLM `mf` 思想，**纯 Python stdlib** 离线拟合轻量化逻辑回归/双线性打分器（特征取自任务元数据：prompt/context 字符数、文件数、`scope_profile` 风险、AST 符号数、历史同 `kind`+`model` 通过率与词袋哈希），数据直接源于本机 SQLite `tasks`+`attempts` | 零外部 API、零第三方包，验证本地工程遥测能否替代 Chatbot Arena 偏好数据训练有效前向路由 |
| **`routellm_sidecar`** | 可选外部 HTTP 适配槽位，对接用户自托管的 `lm-sys/RouteLLM` 本地代理（仅限非 `local_only_projects` 的脱敏实验） | 学术对照：检验通用聊天偏好路由器在真实代码基准集（`benchmarks/standard_suite.json`）上的域迁移有效性与退化幅度 |

### 4.3 分阶段落地路径

- **Phase 1（Shadow 离线回放，零生产风险）**：开启 `router_shadow=True`，在真实任务与标准基准集运行期间并行记录各候选策略的预测分数与实际 `L1`–`L5` 验收结果，避免未经校准的阈值污染 `LOCAL_FIRST` 体验。
- **Phase 2（本地阈值校准）**：借鉴 RouteLLM 校准方法，以本机历史 `attempts` 与门禁通过标签为验证集，按目标强模型调用率（如 10%/20%/30%）标定 `local_mf_offline` 阈值 $\tau$。
- **Phase 3（受控 A/B 实测）**：在 `compare.py` 新增 `--router` 实验矩阵，固定同一硬件、同一上下文窗口与同一任务集对比 `heuristic_v2` / `cascade_verifier` / `local_mf_offline`，仅保留 Pareto 严格占优的策略进入默认推荐。

---

## 5. 许可证合规与采纳结论

| 组件 / 资产 | 许可证 | 关键合规与隐私边界说明 |
| :--- | :--- | :--- |
| **`lm-sys/RouteLLM` 代码与 `mf`/`bert` 权重** | **Apache-2.0** | 商用友好，若直接复用代码需保留原始版权声明与 `NOTICE`。**重大隐私警示**：官方 `mf`/`sw_ranking` 默认调用 OpenAI `text-embedding-3-small` API，会将任务提示词发往外部云端，**与 Synapse `local_only_projects` 安全边界冲突**；若做对照实验必须替换为本地嵌入或严格排除本地受限项目。另 `causal_llm`（基于 Llama-3-8B）额外受 Meta Llama 3 Community License 约束 |
| **`stanford-futuredata/FrugalGPT` 代码** | **Apache-2.0** | 商用友好，需保留版权与许可声明；原仓库为研究原型且耦合商业 API 封装，无直接引入依赖价值 |

### 最终工程采纳建议

1. **禁止引入重依赖（Reject）**：不将 `routellm`（依赖 `torch`/`transformers`/`openai`/`litellm`）或 `FrugalGPT` 包引入 Synapse 核心依赖，坚决守住纯 Python 3.12 stdlib + SQLite 架构。
2. **直接采纳方法论（Adopt）**：采纳 RouteLLM 的 **连续阈值校准与 CPT/APGR Pareto 评估范式**，以及 FrugalGPT 的 **分级预算级联建模**，统一纳入 `compare.py` 与离线实验包指标体系。
3. **适配落地轻量槽位（Adapt）**：在 `engine.py._select_worker_for_task` 的硬护栏之后与 `scheduler.py` 预分析通道旁预留只读可插拔 `RouterPolicy` 实验槽位，先跑 **Shadow 回放 + `local_mf_offline` 纯 stdlib 离线拟合 + `cascade_verifier` 级联对比**，用本地确定性门禁真值驱动路由进化。
