# Synapse V2.1 外部前沿技术调研、真实核验与架构差距审计报告

> **审计对象**：4 个主流开源 AI 软件工程项目（Aider、RouteLLM、MetaGPT、OpenHands）与 5 篇核心学术论文（FrugalGPT、RouteLLM、Planning-Coding Separation、Test-Time Compute Scaling、Scaling Test-time Compute for LLM Agents）
> **基线代码**：Synapse V2.1（本地实码核对：`engine.py`、`solver.py`、`planner.py`、`quality_gates.py`、`context_assembler.py`、`cache_manager.py`、`scheduler.py`、`telemetry.py`、`workspace_iso.py`、`providers.py`、`models.py`、`lab.py`、`project_memory.py`）
> **核心原则**：**Local-First（极限省费、纯 Python 3.12 stdlib + SQLite 轻量内核）**、**事实核验（绝不编造元数据）**、**指标隔离（绝不将论文指标当作 Synapse 实测指标）**、**实验驱动增量演进**。

---

## 1. 研究摘要与真实核验声明

### 1.1 真实性与指标边界声明

1. **外部文献与项目全量联网核验**：本报告涉及的 4 个 GitHub 仓库与 5 篇 arXiv 论文均已于 **2026 年 12 月**通过实时联网检索核对仓库归属、许可证、arXiv 编号、标题、作者与核心结论。对于仅能核对摘要与公开技术文档、未下载全文附表的论文（尤其是 `arXiv:2611.04320`），本报告**严格仅引用已核验的摘要与公开实证结论，绝不编造未观察到的具体 Pass@1 百分比或实验表格数字**。
2. **严禁指标混用（论文指标 ≠ Synapse 实测指标）**：
   - 论文中的成本降幅（如 FrugalGPT 宣称最高 98%、RouteLLM 在 MT-Bench 上超过 85%）和推理扩展增益（如 Snell 等人报告 4x 效率提升与小模型超越 14x 大模型）均产生于特定公开数据集（NLP QA、Chatbot Arena、MATH、GAIA 等）与特定模型组合下，**不可直接外推为 Synapse + 本地 Neutrino-2（16K）+ JevK5 在真实多文件仓库工程中的实测收益**。
   - 本报告中所有涉及 Synapse 性能的数据，均明确标注来源于本仓库本地实测报告（`.synapse/comparison.json`、`.synapse/cache_comparison.json`、`.synapse/jev_eval_report.json`、`.synapse/local_stress.json`），与外部文献指标物理隔离。
3. **不引入重型 Agent 框架**：所有可借鉴机制均以**轻量协议、算法思想、纯 Python 标准库实现或可选零侵入插件**形式落地，保持 Synapse 无重型容器强依赖、无复杂编排框架绑定、全本地可离线运行的核心优势。

---

### 1.2 4 个开源项目联网核验清单

| # | 项目与仓库 | 核验状态 | 许可证（已核验） | 当前架构与关键演进事实 |
|---|---|---|---|---|
| 1 | **Aider**<br>`github.com/Aider-AI/aider` | ✅ 已核验 | **Apache-2.0**<br>（根目录 `LICENSE.txt`，无独立 `NOTICE` 文件） | Paul Gauthier 主导的 CLI-first 本地 Git 结对编程工具；核心包括 **Tree-sitter + NetworkX PageRank Repo Map**、**按模型自适应的编辑格式（`search/replace`、`udiff`、`editor-diff`、`whole`）** 与 **`--architect` 架构师/编辑者双模型分离模式**。 |
| 2 | **RouteLLM**<br>`github.com/lm-sys/RouteLLM` | ✅ 已核验 | **Apache-2.0** | LMSYS Org / UC Berkeley 开源的强弱模型动态路由服务与评测框架；基于 Chatbot Arena 人类偏好数据与数据增强训练路由器，内置 **`mf`（矩阵分解，推荐）、`sw_ranking`、`bert`、`causal_llm`（~8B）与 `random`** 5 类路由器，支持阈值校准与 OpenAI 兼容代理。 |
| 3 | **MetaGPT**<br>`github.com/FoundationAgents/MetaGPT`<br>（原 `geekan/MetaGPT`） | ✅ 已核验 | **MIT** | 以 `Code = SOP(Team)` 为核心的多智能体软件公司仿真框架（对应论文 `arXiv:2308.00352`）；通过固定角色分工（PM / Architect / Project Manager / Engineer / QA / Data Interpreter）与 **Pub/Sub 结构化产物池（PRD、系统设计、API 规范）** 替代自由闲聊，并扩展了 Data Interpreter 与 AFlow 自动工作流搜索。 |
| 4 | **OpenHands**<br>`github.com/All-Hands-AI/OpenHands`<br>→ 现整合至 `github.com/OpenHands/OpenHands`<br>（原 OpenDevin） | ✅ 已核验 | **Open-Core 双许可**：<br>• 核心平台 & `software-agent-sdk`：**MIT**<br>• 企业版 `OpenHands/enterprise`：**PolyForm Free Trial License**（非开源，30天试用限制） | 通用软件工程 Agent 平台（对应论文 `arXiv:2407.16741`）；采用控制面（`openhands-app` + Agent Canvas + PostgreSQL/Redis）与执行面解耦架构，核心机制为 **EventStream（Action/Observation 异步事件流）** 与 **Docker/远端容器沙箱内运行 `ActionExecutor`**。 |

---

### 1.3 5 篇学术论文联网核验清单

| # | arXiv ID | 核验状态 | 精确标题、作者与发表时间 | 已核验核心结论（外部文献口径） | 对 Synapse 的直接启示与适用边界 |
|---|---|---|---|---|---|
| 1 | `arXiv:2305.05176` | ✅ 真实存在 | ***FrugalGPT: How to Use Large Language Models While Reducing Cost and Improving Performance***<br>Lingjiao Chen, Matei Zaharia, James Zou（Stanford，2023 年 5 月） | 提出 Prompt Adaptation、LLM Approximation、**LLM Cascading（级联）**三大降本路径；在 NLP QA/分类等基准上通过学习评分函数动态级联弱→强模型，论文报告匹配最佳单模型（如 GPT-4）时成本最高降低 **98%**，同成本下准确率最高提升 **4%**。 | 验证了“**低成本先行 + 置信/验证失败再升级**”的经济可行性；**边界**：原论文聚焦单轮文本 QA/分类而非多文件代码修改，且依赖可微/可学评分器，而在软件工程中**编译器与单测门禁是更强、零误报的级联判定器**。 |
| 2 | `arXiv:2406.18665` | ✅ 真实存在 | ***RouteLLM: Learning to Route LLMs with Preference Data***<br>Isaac Ong, Amjad Almahairi, Vincent Wu, Wei-Lin Chiang, Tianhao Wu, Joseph E. Gonzalez, M. Waleed Kadous, Ion Stoica（LMSYS / UC Berkeley，2024 年 6 月） | 基于人类偏好数据（Chatbot Arena）+ 领域增强数据训练强弱模型路由器（`mf`、`sw_ranking`、`bert`、`causal_llm`）；论文报告整体可在不损失质量前提下降低 **2x 以上**成本（MT-Bench 降本 **>85%** 保持约 95% GPT-4 质量，经增强后 MMLU 约 **45%**、GSM8K 约 **35%**），且对替换后的未知强弱模型对具备**跨模型迁移能力**。 | 证明**轻量离线特征/矩阵分解路由（毫秒级、零大推理成本）**可行；**边界**：通用对话偏好数据在跨文件工程任务上存在域偏移，必须用 Synapse 本地积累的真实 `(tasks, attempts, quality_gates)` 验收日志校准，而不能直接套用公开 Arena 权重。 |
| 3 | `arXiv:2611.04320` | ✅ 真实存在<br>（⚠️ 特别核验：`2511.04320` 为 NUS 机器人论文 *MacroNav*，`2611.04320` 确系本论文） | ***Planning-Coding Separation in LLM-Based Code Generation: An Empirical Study***<br>Wentao Wang, Zeyu Sun, Ruwei Pan, Yueyi Xiao, Qingyuan Liang, Lu Zhang（北京大学、中科院软件所等，**2026 年 11 月 3 日**提交至 `cs.AI`/`cs.SE`） | 首个系统实证研究“不同 LLM 分别承担规划（Planner）与编码（Coder）”交互规律的论文：① 几乎所有异构 Planner-Coder 组合都与同模型一体化方案同样有竞争力，证明规划与编码可大幅解耦；② 强 Planner + 强 Coder 总体效果最佳；③ **大模型规划 + 小得多的小模型编码的非对称组合**在多场景下可逼近全流程使用大模型的效果；④ 对 Coder 侧进一步训练可在多种不同 Planner 间稳定迁移提效。 | 为 Synapse 的“**高阶 AI 规划（宿主/架构师）+ 本地小模型编码（Neutrino-2）**”提供了直接学术背书；**边界**：该研究主要基于函数级代码生成基准（如 HumanEval/MBPP），多文件仓库级状态一致性与回归防退化仍需工程协议（DAG、读写锁、受保护测试）兜底。 |
| 4 | `arXiv:2408.03314` | ✅ 真实存在 | ***Scaling LLM Test-Time Compute Optimally can be More Effective than Scaling Model Parameters***<br>Charlie Snell, Jaehoon Lee, Kelvin Xu, Aviral Kumar（UC Berkeley / Google DeepMind，2024 年 8 月，ICLR 2025） | 对比验证器引导搜索（PRM + Best-of-N / Beam Search）与顺序迭代修订（Sequential Revision）；发现最优测试时算力（TTC）分配高度依赖**题目难度**：简单/中等题适合顺序修订，难题需要并行搜索，极难题则存在算力收益天花板；**按难度自适应的计算最优策略**相比均匀 Best-of-N 效率提升 **>4x**，且在同 FLOPs 下使小模型在具备非零基线成功率的问题上**超越参数量大 14x 的模型**。 | 直接指导 Synapse V2.1 的策略路由与算力预算：**① 难度分档分配本地尝试预算（而非统一试满 5 次）**；**② 识别小模型零基线“天花板问题”尽早升级而非空耗**；**③ 用可执行 L1/L2 测试替代昂贵神经网络 PRM**。 |
| 5 | `arXiv:2506.12928` | ✅ 真实存在 | ***Scaling Test-time Compute for LLM Agents***<br>King Zhu, Hanhao Li, Si-Wei Wu, Tian-Shun Xing, Dehua Ma 等 14 位作者，Wangchunshu Zhou 通讯（OPPO AI Agent Team / M-A-P，2025 年 6 月） | 首个系统研究面向多步工具智能体的测试时扩展（ATTS）论文，评估并行采样（BoN / Step-wise BoN）、顺序修订、验证与结果融合、轨迹多样化（主要在 GAIA 等多步代理环境验证）；核心四结论：① 扩展测试时算力能持续提升 Agent 表现；② **判断“何时反思/回溯”比每步盲目反思更关键**；③ **List-wise（列表级全局对比）验证与合并**优于点式/两两打分；④ **多样化 Rollout** 可防止陷入次优局部解。 | 对 Synapse Solver 具有极强针对性：① 当前 `Loop Guard` 已契合“精准触发反思”；② 必须把伪 `multi_candidate` 升级为**真多样化采样（差异化温度/策略/上下文视图）+ 测试过滤 + List-wise 择优**。 |

### 1.4 本报告核心发现速览（Executive Summary）

1. **学术与工业范式已高度收敛到 Synapse 的既定主航道**：`arXiv:2611.04320`（规划-编码分离）、Aider `--architect`（架构师/编辑者双模型）、`arXiv:2408.03314`（难度自适应测试时算力）共同验证了 Synapse **“高阶 AI 做轻量架构/蓝图规划 + 本地小模型做原子编码与验证闭环”** 架构方向的正确性。
2. **Synapse V2.1 工程底座扎实，但存在 5 个决定上限的真实代码差距**：
   - **差距 A（最紧迫 / 最高 ROI）**：缺少**结构化增量代码编辑协议（Search/Replace & Unified Diff 解析/模糊匹配/回滚器）**，目前 `models.py` 仍要求自由文本或整文件输出，导致 16K 本地模型易触及 `cap=4096` 输出截断且无法安全自动化落盘。
   - **差距 B（真实逻辑断点）**：`solver.choose_next_step()` 已实现返回 `action="decompose"`，但 **`engine.py`（L912-L990）仅对 `action == "retry"` 建子任务，其余分支一律落入 `escalate`**，导致自动递归拆分从未真正闭环；同时 L2 测试通过数 `tests_passed/tests_total` 未自动回写到 `attempts` 表，削弱了 `evaluate_progress()` 的进展感知能力。
   - **差距 C（伪多候选与零多样性）**：`solver.py` 的 `multi_candidate` 仅为单次提示词指令，且 `models.chat()` 对内置本地模型硬编码 `temperature=0`，无法执行真正的**差异化采样 + 可执行单测筛选**（ATTS/TTC 核心增益来源）。
   - **差距 D（上下文仅限显式指定单文件 Python AST）**：`context_assembler.py` 虽已实测将 `engine.py` 压缩 **86.2%**（`.synapse/local_stress.json`），但不支持跨文件轻量符号图谱（Repo Map）及非 Python 文件（如 `web/*.js`），且超窗时 `compact_python_block` 采用机械 65%/35% 字符串截断，可能拦腰截断函数语法。
   - **差距 E（路由扩展性与测试沙箱边界）**：JevK5 在 Synapse 隐式语义评测中原始分类达 **10/10**，但因 `0.55` 静态置信度阈值把 2 个 `review` 样本（`0.5096`、`0.5466`）误回退为 `code`（`.synapse/jev_eval_report.json`），且 `scheduler.py` 缺乏可插拔路由与影子评测接口；`workspace_iso.py` 仅隔离 Git 分支而未对测试子进程提供轻量 OS 资源/命令策略沙箱。

---

## 2. 七大重点技术方向深度剖析

### 2.1 方向一：大模型规划 + 小模型编码的高效协作模式

#### 外部技术证据与机制拆解
- **实证理论依据（`arXiv:2611.04320`）**：Wang 等人证明规划与编码能力可在不同模型间有效解耦。即使将大参数高阶模型作为 Planner、明显更小的模型作为 Coder，其端到端表现仍可在大量编码任务上逼近全程使用大模型；且优化 Coder 对规划信息的遵循能力可跨不同 Planner 泛化。
- **工程落地标杆（Aider Architect/Editor 与 MetaGPT SOP）**：
  - **Aider `--architect` 模式**揭示了一个关键现实：**强推理模型往往不擅长严格遵循脆弱的文本 Diff 格式，而轻量编码/编辑模型在明确规划约束下执行精确代码修改反而更稳、更快、更便宜**。因此 Aider 将“自然语言技术方案”与“严格格式化的代码补丁”拆分为两阶段交接。
  - **MetaGPT (`Code = SOP(Team)`)** 的精华在于**产物契约化（Artifact-Driven Handoff）**：角色之间不传递冗长对话历史，而是传递严格 Schema 化的中间产物（PRD → 系统架构 → API 签名 → 文件清单），从而抑制多智能体常见的“幻觉级联放大”。

#### Synapse V2.1 现状与深化路径
- **已落地的优势**：Synapse V2.1 已在 `planner.py` 中实现远比自由对话严谨的 **L0–L3 分级工程蓝图协议**（含 Kahn DAG 拓扑校验、静态读写/写写冲突预警、`risk_map` 受保护路径告警、`buffer_status` 滚动补料机制），并通过宿主代理（高阶 AI）产出 JSON 蓝图、由本地 Neutrino-2 按原子任务消费，天然实现了 `arXiv:2611.04320` + MetaGPT 契约化交接的组合形态。
- **核心短板**：
  1. **蓝图细度缺少“编辑定位契约”**：当前蓝图任务包含 `read_files`、`write_files`、`target_function`、`checks`、`test_command`，但缺少**结构化接口契约字段（如 `expected_signatures`、`invariants`、`edit_mode`）**，小模型仍需从自由文本 `prompt` 中自行推断边界条件。
  2. **缺乏规划质量回溯度量**：`planner.py` 记录了 `plans` 与 `plan_requests`，但 `tasks` 表没有 `plan_id` 外键，无法在 `telemetry.py` 中精确核算“**单次高阶 AI 规划蓝图产出了多少个本地一次通过的原子任务（即真实 HIE）**”。

---

### 2.2 方向二：轻量路由器与 Synapse 的 Python + Jev 混合调度对比

#### 外部技术对比：FrugalGPT 级联 vs. RouteLLM 离线路由器
| 维度 | FrugalGPT 级联 (`2305.05176`) | RouteLLM (`2406.18665`) | Synapse 现行 `Python + Jev` (`scheduler.py` + `models.py` + `engine.py`) |
|---|---|---|---|
| **核心决策问题** | 顺次调用模型链，判断当前输出是否达标（事后判定 + 级联升级） | **事前**预测强/弱模型胜率得分，单次路由至强或弱模型 | 三层混合：① `Python 规则 / 决策缓存 / JevK5 异步预分析` 判 **Task Kind**；② `models.route()` 拉普拉斯平滑选 **Reasoning Effort**；③ `engine._select_worker_for_task()` 规则打分选 **Worker** + 事后 Solver 升级 |
| **路由延迟开销** | 串行多次 LLM 推理 + 评分器耗时（高延迟） | `mf` / `bert` 为 **1–20ms**；`causal_llm` 为数百 ms | Python 规则 **<1ms**；缓存命中 **<1ms**；JevK5 CPU 实测均值 **2.89s**（`async` 模式通过后台预分析掩盖，显式集墙钟 **39.8s** vs `sync` **56.8s**） |
| **训练数据依赖** | 需标注各模型在目标任务上的质量/成本对 | 依赖大规模人类偏好数据（Chatbot Arena）+ 领域增强 | **零外部训练依赖**：依赖确定性规则 + 本地实测验收样本（`scored=1`）+ 零样本 JevK5 分类 |
| **对小样本/新模型适应性** | 需重新校准评分阈值 | `mf` 具备一定跨模型迁移性，但对代码仓库复杂度特征不敏感 | 强（自带熔断、置信度回退与拉普拉斯冷启动平滑） |

#### Synapse 本地实测证据揭示的真实问题
查证 `.synapse/jev_eval_report.json`（10 条无显式关键词的隐式工程任务实测）：
- `rules` 模式分类准确率仅 **2/10（20%）**（8 条非 `code` 隐式任务全部退化为默认 `code`）。
- 本机 **JevK5 (`jevk5-4b-v0.3-q5_k_m`, CPU)** 原始 argmax 分类达到 **10/10（100%）**！
- **关键异常**：`scheduler.py` L69 硬编码置信度门槛 `confidence < 0.55` 回退 Python，导致 2 条 `review` 隐式样本（`review-1` 置信度 `0.5096`、`review-2` 置信度 `0.5466`，第二名均为 `fix` 仅 `0.203`/`0.2877`）被强制误回退为 `code`，拉低 `sync` 有效准确率至 **8/10（80%）**、`async` 至 **7/10（70%）**！
- **根因洞察**：对于 5 分类概率分布，单纯检查 `top1 >= 0.55` 忽略了 **Top1-Top2 概率边际（Margin）**（如 `0.51 vs 0.20` 差距高达 `0.31`，远高于随机均匀 `0.20`），导致明明判断正确却被一刀切回退。

#### 演进设计：**保留 Python + Jev 主干，引入可插拔路由与影子评估接口**
绝不应推翻已验证稳定的 `Python 规则 + 决策缓存 + JevK5 async 预分析` 混合体系，而是做三项轻量增强：
1. **定义 `RouterInterface` 可插拔协议**（纯 Python ABC / Protocol）：统一抽象 `classify_kind(task)`、`estimate_difficulty(task)`、`select_worker_and_effort(task, workers, profiles)`，默认实现即为当前 `Python + Jev + Laplace` 路由器，同时允许注册实验路由器：
   - **Tier-0 规则与结构特征路由**（字符长度、AST 复杂度、文件数、`write_files` 数、错误历史）；
   - **Tier-1 轻量统计/线性路由**（基于本地 SQLite `tasks` + `attempts` 验收日志训练的零第三方依赖 Logistic/朴素贝叶斯或可选 `scikit-learn`/RouteLLM `mf` 适配器，毫秒级）；
   - **Tier-2 JevK5 异步语义分类**（将单阈值 `conf >= 0.55` 升级为 **双条件校准**：`conf >= 0.55 OR (conf >= 0.45 and top1 - top2 >= 0.20)`，需用独立测试集验证！）。
2. **Shadow Mode（影子评测模式）**：允许新路由器在后台对真实排队任务输出预测并写入 `telemetry_records`，不干预真实调度，待离线回放证实准确率和 HIE 严格优于基线后再切换。

---

### 2.3 方向三：按难度自适应分配测试时计算（TTC）与小模型多策略搜索

#### 外部技术证据（`arXiv:2408.03314` & `arXiv:2506.12928`）
1. **难度决定最优算力形态（Snell et al., 2024）**：
   - **低难度任务**：单次直出或 1 次轻量顺序修订（Sequential Revision）即达最优，并行采样纯属浪费算力。
   - **中等难度任务**：验证器引导的小批量并行采样（如 $N=2\text{–}4$）与迭代修复结合收益最高，可实现 **>4x 算力效率提升**，甚至让小模型在同算力下击败大 14x 的模型。
   - **极高难度任务（小模型基线成功率 $\approx 0$）**：无论叠加多少次本地采样，通过率均趋近平台期——此时**尽早止损并升级高阶 AI** 才是计算最优（Compute-Optimal）。
2. **软件工程的独特红利——免费且精确的确定性验证器**：
   - 数学/开放问答任务不得不训练昂贵的神经网络 PRM（过程奖励模型），存在奖励黑客风险；
   - 而软件工程拥有 **L1（AST 语法 + 写权限 + 受保护测试守卫）+ L2（单元测试执行）** 这一**确定性、低延迟、零幻觉的外部验证器**！把 Snell 等人与 Zhu 等人的 TTC 范式嫁接到本地编码模型，天然具备比通用推理更高的验证信噪比。
3. **Agent 测试时扩展（ATTS, `arXiv:2506.12928`）的三大实操法则**：
   - **时机精准的反思**：只在门禁失败、进展停滞或出现新异常类时触发，而非每步无条件反思。
   - **Rollout 多样化**：多次采样若沿用相同提示与 `temperature=0`，只会反复产出同一错误补丁（零信息增益）。
   - **List-wise 择优与融合**：当产生多个候选方案（例如全部通过 L1 但部分通过 L2，或均通过 L2 需选最简洁安全实现）时，基于结构化指标（通过测试数 → 变更行数最小 → 无警告 → 必要时单次列表对比）统一评选，优于孤立打分。

#### Synapse V2.1 现存核心差距
1. **`temperature=0` 锁死了采样多样性**：`models.py` L81 对内置本机模型硬编码 `body["temperature"] = 0`。单次 `direct` 执行设为 `0` 有利于复现与缓存，但在 `multi_candidate` 或 `rollback_retry` 时若不支持可控非零采样（如 `temperature=0.3/0.6` 或**提示策略异构采样**：并行尝试 `plan_first` vs `test_first` vs `example_guided`），本质上无法探索不同解空间。
2. **`multi_candidate` 只是提示词外壳**：当前 `solver.py` 仅靠一句“先比较至少两种实现路径，仅输出最终方案”让小模型在单次上下文内自我对比——对 16K 参数受限小模型而言，单次生成内自评极易出现确认偏误且挤压输出 Token。
3. **本地尝试预算未按任务难度动态分配**：`solver.py` 的 `max_local_attempts` 仅按全局模式固定为 `LOCAL_FIRST=5 / BALANCED=3 / FAST=1`，不区分“单函数 500 字符小改”与“跨 3 文件 10K 上下文复杂重构”。

#### 适配 Synapse 的轻量难度自适应 TTC 方案
- **轻量难度分桶（Easy / Medium / Hard）**：在任务入队时根据可观测特征（`context_chars`、涉及文件数、AST 圈复杂度或符号数、`kind`、历史同模块失败率）静态分桶：
  - **Easy**：`effort=low`，1 次 `direct` + 最多 1 次 `debug_loop`（总预算 2 次）；
  - **Medium**：`effort=low/medium`，`direct` → 失败后 `debug_loop`（带精准 traceback）→ 触发 **Best-of-K（$K=2\text{–}3$ 异构策略/温度候选 + L1/L2 自动验测择优，命中即早停 Early-Stop）**；
  - **Hard**：先检查是否应本地/蓝图预拆分，预算内最多 2 轮定向修复 + 1 轮拆分判定，若 L2 通过数零增长立刻触发 `Loop Guard` 升级高阶 AI，避免空耗 5 轮 GPU 时间。

---

### 2.4 方向四：小模型专用上下文管理与精准代码编辑

#### 外部技术剖析：Aider 的“上下文瘦身 + 精准补丁”双引擎
1. **Aider Repo Map（跨文件符号拓扑浓缩）**：
   - 利用 **Tree-sitter** 解析多语言源码生成具体语法树（CST），提取类/函数定义与跨文件引用边；
   - 构建符号引用有向图后，使用 **NetworkX PageRank**（以当前对话涉及文件为个性化偏好权重）选出最关键的跨模块接口签名，硬压在 **1,024–2,048 tokens** 预算内。
   - **本质价值**：让小上下文模型在不读完整仓库的前提下，“看见”全局调用关系与类型签名，大幅降低幻觉 API 与签名不匹配错误。
2. **Aider 模型自适应编辑格式（Edit Formats）对比**：

| 编辑格式 | 输出 Token 消耗 | 小模型格式遵循难度 | 抗“懒惰省略”能力 | 适用场景（针对本地小模型） |
|---|---|---|---|---|
| **Whole File（整文件重写）** | 极高（随文件线性膨胀，易触发 `max_tokens` 截断） | 极低（最稳） | 差（大文件易出现 `# ... 其余不变`） | 仅适合新建文件或 `<150` 行微型文件 |
| **Search / Replace Blocks** (`<<<<<<< SEARCH` / `=======` / `>>>>>>> REPLACE`) | **极低**（仅输出变更片段 + 2–5 行锚点上下文） | **低–中**（无需计算精确行号！） | 强 | **16K 本地小模型修改已有文件的最优首选**；配合容错空白/缩进模糊匹配后成功率显著高于行号补丁 |
| **Unified Diff (`udiff`)** (`@@ -a,b +c,d @@`) | 极低 | 中–高（小模型常算错 hunk 行号计数） | 极强（Aider 证明可显著抑制 GPT-4 Turbo 懒惰编码） | 需宽松忽略 `@@` 行号、改按上下文行匹配定位时方可用于中小模型 |
| **AST 符号替换（Function/Method Replace）** | 低 | 低（指定目标函数名即可替换整函数） | 强 | 高度契合 Synapse 现有的 `--target-fn` 粒度任务！ |

#### Synapse V2.1 现存代码对比与核心短板
- **已验证的亮点**：
  - `context_assembler.py` 的 Python AST 单文件切片（Imports + Interface Skeleton + Target Implementation + SHA-256 缓存）在 `.synapse/local_stress.json` 实测中将 `engine.py`（37,487 字符）压缩至 4,441–7,020 字符（**平均缩减 86.2%**），在 16K 窗口下全部一次通过。
  - `cache_manager.py` 的稳定性分层 Prompt + 缓存亲和调度 + 只读工程结果缓存，在 `.synapse/cache_comparison.json` 实测实现 **1.21x 墙钟加速**（109.75s → 90.59s）与 KV 命中率 **3.68% → 16.68%** 提升。
- **四个突出差距**：
  1. **缺少标准化增量编辑协议与落盘应用器**：Synapse 目前仅生成自由文本，宿主或外部脚本（如 `pilot_level1.py`）不得不自行提取整文件代码块覆写。对于 >200 行的成熟工程文件，整文件重写既容易撞上 `models.py` 的 `cap=4096` 上限，又会破坏前缀缓存与无关代码。
  2. **缺少轻量跨文件 Repo Map**：`context_assembler.py` 仅处理调用方手工传入的 `read_files`，缺乏自动生成“项目级 1K-token 骨架图（Python stdlib `ast` 即可零依赖实现 Python 仓库的 import/符号依赖图与简易 PageRank；JS/TS 等可用轻量正则/可选 `tree-sitter` 插件）”。
  3. **非 Python 语言上下文切片退化为全文塞入**：`context_assembler.py` L152 写死 `path.suffix.lower() == ".py"`，导致连 Synapse 自身的前端文件（`web/app.js` 等）都无法按函数/符号切片。
  4. **超窗压缩会破坏语法完整性**：`compact_python_block()`（L187-L194）按字符做 `65% 头 + 35% 尾` 机械截断，容易在函数中间拦腰截断；应优先降级非目标函数的实现体为签名骨架（Skeleton Degradation），保留完整语法边界。

---

### 2.5 方向五：多策略求解、验证、递归拆分与升级机制

#### 外部启示与 Synapse V2.1 代码级深挖
Synapse V2.1 的 `solver.py`（1,561 行）与 `planner.py`（1,393 行）在架构设计上已经具备很高的完整度：9 种策略定义、11 类确定性错误分类、基于输出哈希/错误哈希/错误阶段推进的 `evaluate_progress()` 与 `Loop Guard`、按 `unblocks_count` 排序的聚簇升级工单、以及仅允许 `status='passed'` 入库的 `experiences` 经验库。

但**逐行审计 `engine.py`、`solver.py`、`planner.py` 与 `quality_gates.py` 之间的胶水层**后，发现了 **4 处实实在在的闭环断点**：

1. **【P0 逻辑断点】`decompose` 决策被 `engine.py` 吞并成了 `escalate`**：
   - `solver.choose_next_step()`（`solver.py` L895-L985）会在检测到 `needs_decomposition`、`context_overflow` 或策略阶梯走到 `decompose` 时明确返回 `{"action": "decompose", "strategy": "decompose", ...}`；
   - 然而 `engine.py`（L912-L990）的 `action == "solve"` 仅写了 `if step["action"] == "retry": ... else: <escalate>`！因此所有 `decompose` 决策都未执行拆分任务，也未调用 `planner.split_task_into_subtasks()`，而是直接把任务置为 `escalated` 扔给了高阶 AI。
2. **【P0 遥测/进展断点】`tests_passed` / `tests_total` 与 `quality_gates` 结果未回写 `attempts`**：
   - `solver.evaluate_progress()`（L725-L735）将“通过测试数提升 `curr_tests > best_tests`”作为判断局部进展的第一优先级信号；
   - 但 `engine._execute_body()`（L1559）调用 `solver.record_attempt()` 时未传入测试结果（默认 `0/0`），`engine.action(..., "reject")` 也仅基于文本 `evidence` 更新 `error_type`，未接入 `quality_gates.run_test_gate()` 的结构化 `passed_count/failed_count`。这会导致“从 1/5 测试通过进步到 4/5 测试通过”在缺乏结构化写入时被 `Loop Guard` 误判为停滞！
3. **【P1 自动化断点】缺乏可选的“受控本地闭环求解器”**：
   - `quality_gates.py` 与 `workspace_iso.py` 目前与 `engine.py` 的执行主循环解耦，仅能由外部宿主逐条手动调用 `worktree` → `run_l1_gate` → `run_test_gate` → `reject` → `solve`。在安全边界可控前提下（声明了 `write_files` + `test_command` 且启用了 worktree 隔离），应允许本地 Engine 按策略预算自动闭环执行“生成补丁 → Worktree 应用 → L1/L2 验证 → 失败带定向反馈切换策略重试 → 通过进入 review/合并 或 停滞升级”，将高阶 AI 彻底从中间机械重试中解放出来。
4. **【P1 经验库污染防线完善】**：
   - `solver.record_experience()` 正确拦截了未验收（`status != "passed"`）与 `lab=1` 任务，但缺少对**架构版本（`arch_version`）或策略负反馈衰减**的记录（`engine.py` 在 `reject` 时尚未调用 `record_experience(..., succeeded=False)`，导致某策略一旦成功过 1 次，即便后续连续失败 3 次，`failures` 字段仍停留在 0，永远排在经验推荐首位！）。

---

### 2.6 方向六：模型能力画像与真实软件工程基准（SWE-bench vs 完整工程 HIE）

#### 行业基准的真实局限（已联网核验）
SWE-bench（及 SWE-bench Verified）虽然把评测从 HumanEval 函数题推进到真实 GitHub 仓库与容器执行测试，但 2024–2026 年的社区与实验室审计揭示了四大结构性偏差：
1. **严重的数据污染与记忆效应**：静态历史 PR（多早于 2024 年）被前沿模型预训练语料吸收，研究表明部分模型仅凭 Issue 描述甚至无需阅读仓库即可复现精确文件路径或原样补丁（Verbatim Overlap），迫使业界转向动态抓取新 Issue 的 **SWE-rebench** 等防污染基准。
2. **前瞻泄漏漏洞（Look-ahead Leakage）**：拥有 Shell 权限的 Agent 若沙箱未彻底剥离 Git 历史，可能通过 `git log --all` 等命令窥见未来提交。
3. **单文件、孤立 Bug 严重偏斜**：SWE-bench Verified 中约 **85%** 的实例仅涉及**单文件局部修改**；当迁移到真实多文件跨模块重构任务时，即便顶级前沿模型的解决率也会出现断崖式下滑（文献与社区实测常从单文件 >70% 跌至多文件 <30%）。
4. **忽略长期演进与经济学效率**：SWE-bench 不衡量“多任务 DAG 依赖连续开发”、“架构基线变更后的局部失效与增量回归”，更不衡量**高阶 AI 交互效率**。

#### 完整工程核心指标：**HIE（High-End AI Interaction Efficiency）**与 Synapse 基准体系差距
对于 Synapse 的 Local-First 定位，真正决定工程价值的不是单题裸分，而是**多模块连续交付的 HIE**：
$$\text{HIE} = \frac{\text{经 L1–L5 真实测试通过并合并的原子工程任务数}}{\text{高阶 AI 规划调用数} + \text{高阶 AI 升级/人工介入次数}}$$
同时辅以四项护栏指标（防止刷高 HIE 却牺牲质量或成本）：
- **首通率（First-Pass Rate）** & **本地独立解决率（Local Independent Rate）**；
- **端到端墙钟时间（Wall Time / Task）**；
- **回归零退化率（L4/L5 Full Regression Pass Rate）**；
- **高阶 AI 上下文消耗量（输入/输出总 Token）**。

**Synapse V2.1 现有画像与评测短板**：
1. **`lab.py` 过薄**：当前仅 5 道微型单轮题目（拓扑排序 JSON、单行分页表达式、默认参数 JSON、越界行号 JSON、接口字段 JSON），无法刻画模型在**精准代码编辑（Search/Replace）、跨文件依赖理解、长上下文稳定性（4K/8K/12K）、以及报错定向修复**上的真实能力边界。
2. **模型能力画像维度不足**：`engine.profiles(db)` 仅按 `(model, revision, kind, selected)` 聚合，缺乏按**上下文粒度桶（`<1K / 1K-4K / 4K-12K / >12K`）**与**编辑格式（`whole` / `search_replace` / `udiff`）**的细粒度画像，导致难以自动为特定模型选择最佳上下文上限与编辑格式。
3. **遥测字段“定义了但未埋点”**：`telemetry.py` 已定义 `queue_wait_ms`、`lines_changed`、`tests_passed`、`tests_total` 与 `high_end_ai`，但 `engine.py` 目前未写入 `queue_wait_ms` 与 `lines_changed`，且 `plans` 导入事件未计入高阶 AI 规划单元计数，使得 `telemetry.compute_analytics()` 尚不能直接输出精确的 **端到端 HIE**（仅能输出代理指标 `high_end_ai_calls`）。

---

### 2.7 方向七：长期运行可靠性、沙箱安全与工程质量控制

#### OpenHands 架构对照分析
OpenHands（`OpenHands/OpenHands`）为工业级自主编码 Agent 设立了高安全标杆：
- **EventStream 架构**：将所有 Agent 意图（`Action`：读文件、改文件、跑命令、浏览网页）与环境回执（`Observation`）解耦为严格排序的持久化事件流，使状态回放、断线恢复、安全审计拦截器、前端实时渲染（WebSocket/SSE）天然统一。
- **容器级沙箱隔离**：每个会话启动一次性 Docker Runtime 容器，容器内运行 `ActionExecutor` 接收指令，主机文件系统、网络策略与资源配额（CPU/RAM/PID）完全隔离。
- **对 Synapse Local-First 的代偿权衡**：OpenHands 的重型多容器栈（Docker + PostgreSQL + Redis + 容器镜像构建）与 Synapse **“Windows 个人电脑双击即启、零 Docker 强依赖、纯 Python 3.12 stdlib + SQLite”** 的定位存在根本冲突。全盘照搬会彻底毁掉 Synapse 的轻量可用性。

#### Synapse V2.1 现有可靠性与安全防线评估
Synapse V2.1 已经构建了相当出色的**轻量级控制面防线**：
- **状态与并发安全**：SQLite WAL 模式、`server.lock` 单实例文件锁、`fencing_token` 防止过期 Worker 迟到写回覆盖（`engine.py` L1540-L1628）、并发读写/写写文件锁、3 次失败 60s 熔断。
- **质量与契约安全**：L1–L5 五级质量门禁、`Protected Test Guard`（Windows 下大小写不敏感防绕过）、Git Worktree 隔离与 `--no-ff` 冲突自动 `--abort` 回滚、`analyze_invalidation` 架构变更精准暂停下游任务。
- **密钥与边界安全**：Windows DPAPI 用户级 API Key 加密、`local_only_projects` 云端隐私隔离围栏、HTTP 仅监听 `127.0.0.1` + Same-Origin + 严格 CSP、`telemetry.py` 正则脱敏与原文剥离。

#### 必须正视的 4 个真实可靠性/安全缺口
1. **【高风险安全缺口】`workspace_iso.run_tests()` 无 OS 级执行沙箱**：
   - 虽然 `subprocess.run(..., shell=False)` 杜绝了 Shell 注入，但若模型生成的代码被自动落盘到 Worktree 并由 `python -m unittest` 执行，恶意或缺陷代码仍拥有**宿主机当前用户的完整读写权限（可修改 Worktree 外的项目/系统文件）、完整网络出站权限与无限制内存/子进程派生权限**（当前仅有 `timeout` 墙钟超时）。
2. **【中风险启动缺口】`Engine.__init__` 未调用 `quality_gates.recover_workspace()`**：
   - `engine.py` L288 启动时仅简单执行 `UPDATE tasks SET status='failed' ... WHERE status='running'`，未联动 `quality_gates.recover_workspace()` 自动检测重复活动提交与孤儿 `task-*` worktree（尤其是异常断电后遗留的临时分支与目录）。
3. **【中风险门禁缺口】L1 语法门禁仅覆盖 `.py`**：
   - `quality_gates.check_python_syntax()` 跳过所有非 `.py` 文件；对包含 `.js`/`.json`/`.css` 的全栈/混合项目（包括 Synapse 自身的 `web/`），L1 无法在运行测试前截获语法错误。
4. **【轻量事件流差距】`events` 表保留上限 500 行且缺少状态重放语义**：
   - `solver.py` 的 `events` 表适合作为面板实时日志流（已有 `EVENT_RETENTION=500` 防膨胀），但不同于 OpenHands 的可重放 `EventStream`，尚缺结构化 `Action/Gate/Merge` 审计记录关联到单次尝试（可通过轻量增强 `attempts` + `telemetry_records` 解决，无需引入消息中间件）。

#### 面向 Local-First 的**三级渐进沙箱防线**（拒绝强绑定 Docker）
- **Tier 0（默认零依赖，所有本机即时可用）**：**命令白名单策略（只允许 `python -m unittest`/`pytest`/`node --check` 等可信测试命令前缀，严禁执行模型自造的任意 Shell 命令）** + 隔离临时环境变量（剥离 `OPENAI_API_KEY` 等敏感环境变量、禁用代理） + Windows **Job Object 内存/子进程配额与强杀树**（纯 `ctypes` 调用 Win32 `CreateJobObjectW` / `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，零第三方依赖，彻底解决超时后僵尸子进程残留！）。
- **Tier 1（可选增强，面向高风险/不可信代码库）**：若本机已安装 Docker / Podman，提供**可选 `sandbox="container"` 插件模式**（只读挂载测试、读写挂载单个 Worktree、`--network=none --memory=2g --cpus=2`），未安装时优雅降级并明确提示安全边界。

---

## 3. 开源项目 & 论文技术对比矩阵

### 3.1 四大开源项目对比矩阵

| 维度 | Aider (`Aider-AI/aider`) | RouteLLM (`lm-sys/RouteLLM`) | MetaGPT (`FoundationAgents/MetaGPT`) | OpenHands (`OpenHands/OpenHands`) | Synapse V2.1（现状基线） |
|---|---|---|---|---|---|
| **核心定位** | 本地 CLI AI 结对编程器 | 强弱 LLM 成本优化路由层 | SOP 驱动多智能体软件公司 | 通用自主软件工程 Agent 平台 | Local-First 异步队列 + 异构协作工程控制面 |
| **开源协议** | Apache-2.0 | Apache-2.0 | MIT | 核心 MIT；企业版 PolyForm Free Trial（非开源） | 本仓库自有（纯 Python 3.12 stdlib + SQLite） |
| **规划-执行分离** | ✅ `--architect` + `--editor-model` | ❌ 仅单次请求强弱二分类路由 | ✅ PM/Architect/Engineer 流水线 | ⚠️ 单主 Agent 循环（支持委派子 Agent） | ✅ 宿主高阶 AI 蓝图 (`planner.py`) + 本地小模型执行 |
| **上下文压缩机制** | ✅ Tree-sitter + NetworkX PageRank Repo Map（~1–2K tokens） | ❌ 无代码上下文管理 | ⚠️ 角色订阅过滤结构化文档 | ⚠️ 截断/历史摘要（Condenser） | ✅ Python AST 切片（实测减 86.2%）+ 动态窗口裁剪 + 三层缓存 |
| **精准代码编辑** | ✅ 极强（`search/replace`、`udiff`、`editor-diff`、`whole` 自动适配） | ❌ 无 | ⚠️ 整文件重写为主 | ✅ 文件编辑工具 + Shell 补丁 | ❌ **短板**：尚无结构化 Search/Replace 或 Diff 解析应用器 |
| **路由/调度能力** | 静态指定主/编辑模型 | ✅ 偏好学习路由器（`mf`/`bert`/`sw_ranking`/`causal_llm`） | 按角色静态绑定模型 | 单模型或配置化模型 | ✅ Python 规则 + 缓存 + JevK5 `async` 预分析 + 异构 Worker 池 |
| **质量门禁与重试** | 自动 lint / test 触发对话修复 | ❌ 无验证闭环 | QA 角色生成/运行测试 | 容器内执行测试观测反馈 | ✅ L1–L5 门禁 + Protected Test Guard + Loop Guard + 经验库 |
| **沙箱与隔离级别** | 主机本地 Git 提交（无容器隔离） | 无代码执行 | 本地或可选沙箱执行 | ✅ 强隔离：Docker / 云容器 + `ActionExecutor` | Git Worktree 隔离 + 写契约校验（无 OS 进程/网络沙箱） |
| **运行时依赖重量** | 中（tree-sitter、networkx、litellm 等大量 PyPI 依赖） | 中–重（PyTorch / Transformers / 路由权重下载） | 重（异步多角色框架 + 大量第三方依赖） | 极重（Docker + App Server + DB/Redis + 镜像） | **极轻**：纯 Python 3.12 stdlib + SQLite，零外部包可运行 |
| **对 Synapse 适配度** | **★★★★★（极高）**：Edit Format 与轻量 Repo Map 思想最契合 | **★★★★☆（高）**：适合做可选路由插件与离线校准方法论 | **★★★☆☆（中）**：仅借鉴 SOP 产物契约，拒绝多角色闲聊重框架 | **★★★☆☆（中）**：借鉴事件审计语义与可选容器接口，拒绝强绑 Docker | — |

### 3.2 五篇核心论文对比矩阵

| 论文 | 核心问题 | 关键算法 / 实验发现 | 实验范围与局限（严禁误用） | 对 Synapse 的直接转化点 |
|---|---|---|---|---|
| **FrugalGPT**<br>(`2305.05176`, 2023) | 如何降低商业 LLM API 调用成本 | LLM 级联（弱→强按序调用 + 评分函数判定停止）；论文在 NLP 基准报告最高省 98% 成本或同成本 +4% 准确率 | 面向单轮 NLP QA/分类；串行级联增加尾延迟；评分函数需针对任务训练 | 用 **L1/L2 可执行测试门禁** 替代学习型评分器，构成“本机免费先试 → 验证不过再升级”的确定性工程级联 |
| **RouteLLM**<br>(`2406.18665`, 2024) | 如何在调用前路由到强/弱模型 | 偏好数据训练 `mf`/`bert`/`sw_ranking`/`causal_llm`；论文报告整体降本 >2x（MT-Bench >85%，增强后 MMLU ~45%、GSM8K ~35%），具跨模型迁移性 | 依赖 Chatbot Arena 偏好分布，在仓库级编程任务上存在域偏移；仅二元强/弱路由 | 保留 Python+Jev 主干，增加可插拔 `RouterInterface` 与 **Shadow Mode**，用 Synapse 真实本地验收日志训练轻量难度/路由模型 |
| **Planning-Coding Separation**<br>(`2611.04320`, 2026.11) | 规划与编码由不同 LLM 承担是否有效 | 首个系统实证研究：异构 Planner-Coder 普遍与单模型持平；**大模型规划 + 小模型编码**可逼近全程大模型；Coder 微调可跨 Planner 泛化 | 聚焦函数级代码生成（HumanEval/MBPP 等），未覆盖跨文件 DAG 演化与并发写冲突 | 理论验证 Synapse L0–L3 蓝图分离架构；推动规划产物进一步向**小模型友好的微规格/接口契约**演进 |
| **Test-Time Compute Scaling**<br>(`2408.03314`, 2024) | 测试时扩展算力能否替代增大模型参数 | 按难度自适应分配 TTC（简单→修订，中等→搜索，极难→上限止损）；比均匀 BoN 效费比 **>4x**，同 FLOPs 小模型可超越 **14x 大模型** | 聚焦数学推理 + 神经网络 PRM；前提是小模型基线成功率非零（零基线题扩展无效） | 为 `solver.py` 引入**按任务难度动态分配预算** + 零进展早止损机制，把有限本地 GPU 算力集中在中等难度收益最高区间 |
| **Scaling Test-time Compute for LLM Agents**<br>(`2506.12928`, 2025) | 多步工具智能体如何有效扩展测试时算力 | 4 大结论：① TTC 提升 Agent 表现；② **把握反思时机**优于盲目高频反思；③ **List-wise 验证与融合**最优；④ **Rollout 多样化**提升显著 | 主要在 GAIA 等多步通用工具环境评估；多轨迹探索显著增加总 Token 消耗 | 将伪 `multi_candidate` 升级为**真多样化采样（异构策略/非零温度）+ L1/L2 测试过滤 + List-wise 精简度择优**，并通过早停控制本地耗时 |

---

## 4. 许可证合规分析表

本节严格区分 **“思想/算法借鉴（不受版权限制）”**、**“作为独立可选外部包调用”** 与 **“直接复用/修改源码”** 三类边界，确保 Synapse 长期合规、无许可证污染风险。

| 外部项目 / 组件 | 核验许可证 | OSI 开源？ | 商业/衍生使用义务 | 允许的借鉴/复用方式 | 严禁越过的红线 |
|---|---|---|---|---|---|
| **Aider**<br>(`Aider-AI/aider`) | **Apache-2.0**<br>（含明确专利授权条款） | ✅ 是 | 若直接复制/修改其代码分发，必须：① 附带完整 Apache-2.0 `LICENSE`；② 保留原有版权/专利/归属声明；③ 在修改过的文件中**显著注明变更内容**；④ 若上游未来新增 `NOTICE` 文件须完整保留。 | • **推荐（零合规负担）**：仅借鉴其**架构思想与格式约定**（如 `SEARCH/REPLACE` 标记协议、PageRank 符号图思路），在 Synapse 内以纯 Python 独立净室重写。<br>• **允许（若复用源码）**：完整履行 Apache-2.0 归属与变更标注义务。 | 禁止直接拷贝 `aider/coders/*` 或 `repomap.py` 代码片段却删除版权头与 Apache-2.0 声明；注意 Apache-2.0 与 GPLv2 不兼容（若 Synapse 未来选择 GPLv2 则不可合入 Apache-2.0 源码，与 MIT / Apache-2.0 / GPLv3 兼容）。 |
| **RouteLLM**<br>(`lm-sys/RouteLLM`) | **Apache-2.0** | ✅ 是 | 同 Apache-2.0 义务；**额外注意模型权重/数据集许可**：Hugging Face 上的预训练路由权重或底层 Chatbot Arena 偏好数据可能附带独立的数据集许可（如 CC-BY / Non-Commercial 限制），需逐一核对模型卡！ | • **推荐**：仅在 Synapse 定义轻量 `RouterInterface`，允许用户自行 `pip install routellm` 作为**可选外部插件**调用；或基于 Synapse 自身 SQLite 验收数据净室实现轻量路由算法。 | 禁止未核对数据集条款即打包分发第三方预训练路由权重或将非商用数据混入商用发布包。 |
| **MetaGPT**<br>(`FoundationAgents/MetaGPT`) | **MIT** | ✅ 是 | 极为宽松：若复制/分发其源码，仅需保留原版权声明与 MIT 许可文本。 | • **推荐**：仅吸收其“**结构化产物契约驱动交付**”的设计范式，强化 Synapse `planner.py` 蓝图字段，不引入 MetaGPT 运行时依赖。 | 禁止复制源码后去除原 MIT 版权声明。 |
| **OpenHands 核心**<br>(`OpenHands/OpenHands`, `software-agent-sdk`) | **MIT** | ✅ 是 | 保留版权声明与 MIT 许可文本即可自由使用、修改与分发。 | • **推荐**：参考其 `Action`/`Observation` 结构化事件模型及容器安全配置理念，在 Synapse 内独立实现轻量事件审计与可选容器沙箱接口。 | 必须严格核实来源文件路径确属 MIT 核心仓库，不误采企业版代码。 |
| **OpenHands Enterprise**<br>(`OpenHands/enterprise`) | **PolyForm Free Trial License** | ❌ **否（仅源码可见）** | 仅允许每个日历年最多 **30 天试用**，无商业许可协议禁止生产使用、修改分发或衍生开发。 | **仅可阅读公开功能列表了解行业需求**。 | **绝对红线：严禁复制、参考实现细节、反编译移植或直接依赖 `OpenHands/enterprise` 中的任何代码！** |
| **生态可选依赖（仅按需）**<br>`tree-sitter` / `tree-sitter-language-pack` / `networkx` | `tree-sitter`: **MIT**<br>`networkx`: **BSD-3-Clause**<br>各语言语法包：多为 **MIT**（少数如个别 grammar 需逐项核查） | ✅ 是 | 均属宽松许可，保留版权声明即可；若作为 `optional` 依赖由用户按需安装，Synapse 核心仓库无需内置其源码。 | 若未来扩展多语言 Repo Map，作为**可选增强依赖**动态探测导入（`try: import tree_sitter`），缺失时无缝回退纯 stdlib Python AST + 正则骨架提取。 | 禁止把可选第三方包变成 Synapse 核心启动的硬依赖；禁止未经逐项核查就批量打包未知许可的第三方 grammar 二进制。 |

---

## 5. 可借鉴 / 可复用机制清单（不引入重型 Agent 框架）

### 5.1 值得吸收的轻量高收益机制（按“纯 Python stdlib + SQLite 友好度”筛选）

| 编号 | 机制名称 | 思想来源 | 轻量落地方式（零重型框架） | 预期工程收益 |
|---|---|---|---|---|
| **M1** | **Search/Replace 精准补丁协议 + 模糊匹配应用器** | Aider `diff` / `editor-diff` | 新增纯 stdlib `patch_applier.py`（~250 行）：解析 `<<<<<<< SEARCH / ======= / >>>>>>> REPLACE` 与可选整函数替换，支持精确匹配 → 忽略行尾空白匹配 → 缩进归一化匹配，失败返回精确锚点诊断，不污染原文件。 | 解决 16K 本地小模型改大文件易撞 `max_tokens=4096` 与“懒惰省略”问题，大幅降低输出 Token 与落盘错误率。 |
| **M2** | **轻量项目级 Repo Map（Python AST 符号图 + 简易 PageRank）** | Aider Repo Map | 在 `context_assembler.py` 扩展零依赖图构建器：用 stdlib `ast` 提取全仓 `.py` 的模块导出、类/方法签名与 `import`/调用边，30 行纯 Python 幂迭代计算 PageRank（以 `read_files`/`write_files` 为个性化种子），预算硬控在 800–1,500 tokens，SHA-256 增量缓存。 | 跨文件改接口时小模型能看见调用方签名，减少 `ImportError`/`TypeError` 与破坏调用方契约。 |
| **M3** | **AST 骨架渐进降级压缩（替代机械头尾截断）** | Aider Repo Map + Synapse `context_assembler.py` | 改进 `compact_python_block()`：超窗时优先保留 `target_function` 完整体，将其余函数体折叠为 `def foo(...): ...`，仅在骨架仍超窗时才截断尾部。 | 防止超窗时拦腰截断函数语法，保护 KV Prefix 稳定性与代码语义完整性。 |
| **M4** | **真实闭环 `decompose` + `tests_passed` 进展回写** | Planning-Coding Separation (`2611.04320`) + Synapse `planner.py`/`solver.py` | 修复 `engine.py` `solve` 分支对接 `decompose`；将 `quality_gates.run_test_gate()` 的 `passed_count/failed_count` 写回 `attempts`，并在 `reject` 时记录策略负反馈到 `experiences`。 | 打通 V2 设计已备好的递归拆分与精准进展感知，减少误触发 Loop Guard 与无效升级。 |
| **M5** | **难度自适应 TTC + 真多样化 Best-of-K 早停** | Snell et al. (`2408.03314`) + ATTS (`2506.12928`) | 按任务粒度/复杂度分档（Easy/Medium/Hard）分配尝试上限；允许 `multi_candidate` 与 `rollback_retry` 使用差异化策略/可控 `temperature` 生成 $K=2\text{–}3$ 候选，在独立 Worktree 跑 L1+L2，**首个全通即早停**，多候选均通时按最小 diff 行数 List-wise 择优。 | 释放本地小模型在中等难度任务上的真实上限，避免简单题空耗与极难题死循环。 |
| **M6** | **可插拔 `RouterInterface` + Jev Top1-Top2 边际校准 + Shadow Mode** | RouteLLM (`2406.18665`) + FrugalGPT (`2305.05176`) | 保留 `Python + Jev` 默认路由；在 `scheduler.py` 暴露标准路由协议接口与影子评测记录；针对 Jev `review` 类误回退引入边际校准实验项；支持后续用本地验收样本训练零依赖轻量统计路由器。 | 兼顾零外部依赖稳定性与数据驱动演进空间，所有路由变更先影子验证再切流。 |
| **M7** | **端到端真实 HIE 指标 + 小型多文件本地回归基准套件** | SWE-rebench 防污染思想 + Synapse `telemetry.py` | 补齐 `tasks.plan_id`、埋点 `queue_wait_ms` 与 `lines_changed`，扩展 `lab.py` 为多级工程基准（含单文件 Search/Replace、跨 3 文件接口演进、报错定向修复），直接输出真实 HIE。 | 建立诚实、无污染、针对本地小模型的黄金评估尺子，防止凭感觉调优。 |
| **M8** | **Win32 Job Object 轻量进程沙箱 + 命令白名单 + 可选容器接口** | OpenHands 沙箱边界思想（去重型化） | 用纯 Python `ctypes` 封装 Win32 Job Object 限制测试子进程内存与进程树强杀；增加可信测试命令前缀白名单与环境变量剥离；保留可选 `container` 执行适配器供高敏场景按需开启。 | 零 Docker 强依赖下堵住最危险的僵尸进程、密钥环境变量泄露与越界命令风险。 |

### 5.2 明确拒绝引入的“重型反模式”

| 反模式 | 来源 | 拒绝理由（与 Synapse Local-First 冲突点） |
|---|---|---|
| **强制 Docker-in-Docker / PostgreSQL / Redis 全家桶** | OpenHands | 破坏 Windows 单机即开即用与零运维成本优势，在消费级本机上与本地模型争夺内存和启动时间。 |
| **多角色拟人化自由对话群聊（PM↔Architect↔QA 轮流喊话）** | MetaGPT 自由多轮变体 | 对 16K 本地小模型极易引发上下文膨胀、指令漂移与幻觉放大；Synapse 的单向结构化蓝图 + 确定性门禁远更可靠省费。 |
| **重型神经网络 PRM / 8B Causal Router 常驻显存** | 学术 PRM / RouteLLM `causal_llm` | 挤占本地 GPU 显存，抢夺 Neutrino-2 推理与 KV Cache 空间；软件工程直接用 L1/L2 可执行测试与 CPU/毫秒级路由性价比高出数量级。 |
| **重型 Agent SDK 依赖链（LangChain / LiteLLM / 复杂向量库）** | 通用 Agent 生态 | 引入数百 MB 依赖与脆弱版本冲突，破坏 Synapse 纯 Python 3.12 stdlib + SQLite 的极简可维护性。 |

---

## 6. Synapse V2.1 现有代码差距分析与轻量增量优化路线

### 6.1 逐模块实码差距总表（100% 对照真实文件）

| 模块文件 | 现有已实现能力（核实） | 真实代码差距 / 缺陷位置 | 优先级 |
|---|---|---|---|
| `engine.py` | 队列持久化、DAG 依赖锁、读写冲突锁、异构池选 Worker、`fencing_token`、`solve` 入口、ADR 表 | ① L912-L990：`choose_next_step` 返回 `action="decompose"` 时落入 `else` 直接 `escalate`，未接通 `planner.split_task_into_subtasks`；<br>② L288 启动恢复仅粗暴把 `running` 置 `failed`，未调用 `quality_gates.recover_workspace()` 查孤儿 worktree 与重复提交；<br>③ L1559 / L1056：`attempts` 未回写 L2 测试数，`reject` 未写入负反馈到 `experiences`；<br>④ L1607 遥测未填 `queue_wait_ms`、`lines_changed`，`tasks` 表缺少 `plan_id` 关联。 | **P0** |
| `models.py` | OpenAI Chat / Jev `/v1/systemone` 适配、Laplace 选档、动态窗口裁剪 | ① L81 内置模型硬编码 `temperature=0`，无法支持多样化 Best-of-K 采样；<br>② L21 `GUIDES["code"]` 无结构化 Search/Replace 补丁输出协议约束；<br>③ L118 `route()` 仅按 `(model, revision, kind, effort)` 选档，未融合任务粒度/难度维度。 | **P0** |
| `context_assembler.py` | Python AST 单文件提取（SHA-256 缓存，实测缩减 86.2%）、行范围提取、`fit_to_context_window` | ① 仅支持显式指定 `.py` 文件，无项目级跨文件轻量 Repo Map；<br>② L152 非 `.py`（如 `.js`/`.ts`）无法提取符号骨架；<br>③ L187 `compact_python_block()` 采用机械 65%/35% 字符串截断，可能破坏函数语法完整性。 | **P1** |
| `solver.py` | 3 模式策略、9 策略定义、11 类错误分类、进展检测、Loop Guard、聚簇升级、经验库 | ① `multi_candidate` 仅为单次文本提示，非真多候选采样 + 测试择优；<br>② `max_local_attempts` 按模式固定（5/3/1），未按任务难度自适应缩放；<br>③ 升级工单已按 `unblocks_count` 排序，但未结合难度上限做极难题早止损。 | **P1** |
| `scheduler.py` | `async`（lookahead=4）/ `sync` / `rules`、熔断 60s、决策缓存快捷路径 | ① L69 硬编码 `confidence < 0.55` 回退，在 `.synapse/jev_eval_report.json` 导致 2 条正确 `review` 样本误回退 `code`；<br>② 缺少可插拔 `RouterInterface` 与影子评估（Shadow Mode）钩子。 | **P1** |
| `quality_gates.py` & `workspace_iso.py` | L1–L5 门禁、Protected Test Guard、Git Worktree 隔离与安全合并、架构变更失效分析 | ① `run_tests()` 无 OS 进程资源隔离（Windows 下缺 Job Object 进程树强杀/内存上限、缺环境变量脱敏与命令白名单）；<br>② `run_l1_gate` 仅检查 `.py` 语法，未提供 `.js`/`.json` 轻量检查；<br>③ 缺少结构化补丁应用与干跑（dry-run）校验门禁。 | **P1** |
| `planner.py` | L0–L3 蓝图校验、Kahn 拓扑排序、冲突/风险警告、原子导入、滚动补料、子任务拆分 | ① `tasks` 未记录来源 `plan_id`，难以按规划版本归因通过率与 HIE；<br>② 蓝图任务规范缺可选 `edit_mode` / `expected_signatures` 契约字段。 | **P2** |
| `telemetry.py` & `lab.py` | 异步批量落库、敏感脱敏、8 域真实分析、样本护栏只读建议、JSON/CSV 导出 | ① `lab.py` 仅 5 道微型单轮题，缺少本地多文件/编辑/修复基准套；<br>② `overview` 尚无端到端真实 HIE 汇总指标（目前仅代理指标 `high_end_ai_calls`）；<br>③ 模型画像未按粒度桶 × 编辑格式交叉统计。 | **P2** |
| `cache_manager.py` | 分层 Prompt、两级决策缓存、只读工程结果缓存、亲和调度防饥饿 | 整体扎实（实测 1.21x 加速）；可微调：在 `multi_candidate` 同前缀多采样时确保共享前缀 100% 字节一致，最大化多候选 KV Cache 复用（让 Best-of-3 的第 2、3 次采样仅付解码成本，几乎免预填充成本！）。 | **P2** |

---

### 6.2 分阶段轻量增量优化路线（P0 / P1 / P2）

#### Phase P0（立即修复的闭环断点与最高 ROI 基础设施 —— 预计 1–2 周）

1. **P0-1：新增零依赖 `patch_applier.py`（Search/Replace 精准补丁协议 + 模糊匹配器）**
   - 范围：独立新模块 + 单元测试；支持 `SEARCH/REPLACE` 块解析、精确→空白容忍→缩进对齐三级匹配、行级 `lines_changed` 统计、原子写回与 L1 前干跑验证。
   - 价值：直接突破 16K 本地小模型在 >200 行真实文件上的修改瓶颈，防止 `finish_reason="length"` 截断。
2. **P0-2：打通 `engine.py` ↔ `solver.py` ↔ `planner.py` ↔ `quality_gates.py` 四方断点**
   - 修复 `engine.action(..., "solve")` 中 `step["action"] == "decompose"` 误入 `escalate` 的分支：自动派发 `strategy="decompose"` 任务，并在解析出 `NEEDS_DECOMPOSITION` 子任务清单后提供一键/自动 `planner.split_task_into_subtasks()` 落地能力。
   - 在 `attempts` 与 `engine.action(..., "reject")` / 验收链路中支持回传结构化 `tests_passed`/`tests_total` 与 `lines_changed`，且在驳回时向 `experiences` 写入 `succeeded=False` 负反馈。
   - 在 `Engine.__init__` 接入只读诊断或受控 `quality_gates.recover_workspace()`，启动即暴露孤儿 worktree 与重复提交。
3. **P0-3：补齐遥测空洞与 HIE 基础字段**
   - `tasks` 表增量迁移 `plan_id INTEGER`（兼容旧库）；在 `claim` 与 `execute` 埋点真实 `queue_wait_ms`；在 `telemetry.compute_analytics()` 增加基于 `plans` + `escalations` + `remote_calls` 的**可审计 HIE 指标**（仍诚实标注“不含宿主外部未登记对话”）。

#### Phase P1（核心能力跃升：真多策略 TTC、轻量 Repo Map、可插拔路由与轻量沙箱 —— 预计 2–4 周）

4. **P1-1：难度自适应 TTC 与真多样化 Best-of-K（配合 KV 前缀复用）**
   - 允许 `models.chat()` 接受任务级显式 `temperature` / `seed` 覆盖（默认仍为 `0` 保持兼容）。
   - 将 `multi_candidate` 升级为受控 **Best-of-K（$K=2\text{–}3$，异构策略或温度，复用相同 System+共享源码前缀以吃满 KV Cache）+ Worktree L1/L2 自动验测 + 首次全通早停 + List-wise 最小改动择优**。
   - 引入 Easy/Medium/Hard 静态难度分桶，动态缩放 `max_local_attempts`（例如 `2 / 4 / 3+早升级`）。
5. **P1-2：轻量跨文件 Repo Map 与 AST 骨架渐进降级**
   - 在 `context_assembler.py` 增加纯 stdlib Python 仓库符号图 + 30 行 PageRank 排序（硬限 1K tokens，SHA-256 增量缓存），支持显式 `--repo-map` 开启；对 `.js`/`.ts` 增加轻量正则导出/函数签名提取（并预留可选 `tree-sitter` 探测钩子）。
   - 升级 `compact_python_block()` 为“非目标函数体先折叠为签名骨架”的语法保真压缩。
6. **P1-3：可插拔 `RouterInterface` + Jev 边际阈值校准 + Shadow Mode**
   - 在 `scheduler.py` 抽象 `RouterInterface`，保留 `Python + Jev` 默认实现；增加影子模式（Shadow Router）并行记录候选路由决策，支持接入零依赖本地统计路由器或可选 RouteLLM 适配器。
   - 针对 Jev `review` 误回退实施 Top1-Top2 边际校准实验。
7. **P1-4：Windows 轻量进程沙箱（Job Object + 命令白名单 + 环境变量隔离）**
   - 在 `workspace_iso.run_tests()` 中引入纯 `ctypes` Win32 Job Object（内存上限 + 超时强杀整棵子进程树）、环境变量敏感键过滤、以及可配置测试命令白名单；L1 门禁扩展可选 `.json` 解析与 `node --check`（若系统存在 node）。

#### Phase P2（长期演进与数据闭环 —— 持续迭代）

8. **P2-1：多维度模型能力画像 & 真实微型仓库评测集（`lab.py` v2）**
   - 扩展 `lab.py` 新增 10–15 道隔离本地微型仓库任务（覆盖 Search/Replace 编辑、跨 2–3 文件接口修改、单测报错修复、长上下文定位），无网络依赖、零数据污染，支持一键回归对比版本间真实 HIE 变化。
   - 扩展 `models.route()` 与 `telemetry.py` 支持 `模型 × 粒度桶 × 编辑格式` 交叉画像，自动为不同本地/远端模型匹配最优编辑格式（如小模型默认 `search_replace`，极小文件用 `whole`）。
9. **P2-2：可选容器沙箱插件与本地统计路由器自学习**
   - 为高敏/不可信第三方仓库提供完全可选的 `Docker/Podman` 隔离运行器插件（默认关闭，不增加核心依赖）。
   - 当本地已验收样本积累超过 200+ 条后，基于 `tasks` + `attempts` 离线拟合轻量难度预测与策略先验排序器（先经 Shadow Mode 验证通过再启用）。

---

### 6.3 强制真实对照实验验证矩阵（不通过实验不合入默认路径）

遵循 **“绝不把论文数字当本地实测收益”** 的工程纪律，以下高影响改动**必须**在隔离临时库与真实本机 **Neutrino-2（16K）+ JevK5** 上完成 A/B 对照实验，结果持久化至 `telemetry.experiments` 表并满足准入门槛后方可默认开启：

| 实验编号 | 待验证优化项 | 对照组（Baseline） | 实验组（Treatment） | 核心评估指标（实测） | 合入默认路径准入门槛 |
|---|---|---|---|---|---|
| **EXP-1** | **Search/Replace 精准补丁协议（P0-1）** | 整文件重写（`whole`） | `SEARCH/REPLACE` 补丁 + 模糊匹配器 | L1+L2 一次通过率、输出 Token、`finish_reason=length` 截断率、单任务墙钟耗时 | 在 200–800 行真实文件修改集上：通过率 **≥ 对照组** 且输出 Token 降低 **≥ 30%**、截断率显著下降 |
| **EXP-2** | **Jev Top1-Top2 边际置信度校准（P1-3）** | 现行 `conf >= 0.55` 硬阈值 | `conf >= 0.55 OR (conf >= 0.45 and margin >= 0.20)` | 隐式任务集（≥ 20 条，涵盖 5 类 + 边界模糊例）分类准确率与误判率 | 总体准确率严格提升（如 80% → ≥ 90%），且**不引入新的高风险误分类（如 `review`/`plan` 误判为可缓存或低档）** |
| **EXP-3** | **真多样化 Best-of-K + 早停（P1-1）** | 现行顺序阶梯单采样（`temperature=0`） | 中等难度任务失败后启用 $K=3$ 异构策略/非零温度采样 + 共享前缀 KV 复用 + L2 早停 | 最终通过率、升级率（Escalation Rate）、总墙钟耗时、KV Cache 命中率、HIE | 在本地首次失败任务集上：本地修复率提升 **≥ 15%** 或升级率下降 **≥ 20%**，且总墙钟增幅可控（KV 命中率 ≥ 60%） |
| **EXP-4** | **轻量 Python Repo Map（P1-2）** | 仅手工传入 `read_files` | `read_files` + 1K-token PageRank Repo Map 放入稳定 System 前缀 | 跨文件依赖任务 `ImportError`/`TypeError` 比例、首次通过率、Prompt Token 增幅与耗时 | 跨文件任务接口/导入错误率下降 **≥ 25%**，且不触发 16K 上下文溢出或显著拖慢首通任务 |
| **EXP-5** | **AST 骨架渐进降级压缩（P1-2）** | 现行 65%/35% 字符串头尾截断 | 非目标函数体先折叠为签名骨架 | 12K–24K 超窗任务 L1 语法通过率、最终通过率 | 超窗任务通过率显著高于基线且零语法残片误导 |
| **EXP-6** | **本地轻量统计路由器（P2-2）** | 现行 `Python 规则 + JevK5 async` | Shadow Mode 并行评估轻量特征分类器 + Jev 兜底 | 分类准确率、路由 P95 延迟、CPU 占用、下游验收通过率 | Shadow 阶段 ≥ 100 条真实样本上准确率不低于 Jev 基线且 P95 延迟显著降低 |

---

## 7. 总结：对 Synapse V2.1 演进的最终审计意见

Synapse V2.1 的底层架构选择（**高阶 AI 轻量蓝图规划 + 本地小模型执行 + SQLite 持久队列 + Python/Jev 混合调度 + 五级确定性质量门禁 + 三层缓存**）经外部 4 个头部开源项目与 5 篇核心论文（含 2026 年 11 月最新 `arXiv:2611.04320`）交叉审计，**战略方向完全正确，且在轻量级 Local-First 赛道具备显著差异化优势**。

下一阶段最不应做的是“引入重型多智能体或强绑 Docker 容器架构”，而应聚焦三件**投入最小、杠杆最高**的增量工程：
1. **补齐精准代码编辑最后一公里**（`Search/Replace` 补丁协议 + 模糊匹配器，解放 16K 小模型修改中大型文件的能力）；
2. **打通已有 V2 模块间的闭环断点**（`engine.py` 真正接通 `decompose` 自动拆分、测试通过数回写 `attempts`、驳回负反馈写入 `experiences`）；
3. **升级真实测试时计算与诚实度量体系**（可控多样化 Best-of-K + 共享前缀 KV 复用 + L1/L2 早停、可插拔 `RouterInterface` + Jev 边际校准、Win32 Job Object 轻量沙箱，以及全量 A/B 实验护栏验证真实 HIE 提升）。
