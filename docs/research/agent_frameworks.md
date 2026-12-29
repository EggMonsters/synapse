# 代理框架架构调研：MetaGPT 与 OpenHands 对 Synapse V2.1 的启示

> **调研范围**：MetaGPT（`FoundationAgents/MetaGPT`）与 OpenHands（`OpenHands/OpenHands`，原 `All-Hands-AI/OpenHands` / OpenDevin）  
> **对照基线**：Synapse V2.1 纯 Python 3.12 标准库 + SQLite 架构（`engine.py`、`solver.py`、`context_assembler.py`、`cache_manager.py`、`scheduler.py`、`quality_gates.py`、`workspace_iso.py`）  
> **核心结论**：**严禁整包引入重型代理框架**；应以零第三方依赖的方式，有选择地吸收 **SOP 产物契约、因果事件流信封、分级沙箱边界协议** 三项轻量模式。

---

## 1. 文献、仓库与核心架构核验

### 1.1 MetaGPT（SOP 与产物驱动规划）

- **官方仓库**：`https://github.com/FoundationAgents/MetaGPT`（早期位于 `geekan/MetaGPT`）
- **核验论文**：Sirui Hong, Mingchen Zhuge, Jonathan Chen, Xiawu Zheng, Yuheng Cheng, Jinlin Wang, Ceyao Zhang, Zili Wang, Steven Yau, Zijuan Lin, Liyang Zhou, Chenyu Ran, Lingfeng Xiao, Chenglin Wu, Jürgen Schmidhuber (2023/2024). *MetaGPT: Meta Programming for A Multi-Agent Collaborative Framework*. **arXiv:2308.00352**（2023 年 8 月发布，**ICLR 2024 Oral**）。
- **许可证**：**MIT License**（全仓单一 MIT 许可）。
- **核心架构机制**：
  1. **`Code = SOP(Team)` 流水线**：将软件工程标准作业程序（SOP）编码为角色协作链（Product Manager $\rightarrow$ Architect $\rightarrow$ Project Manager $\rightarrow$ Engineer $\rightarrow$ QA），避免自由对话式多代理在长链路中产生“级联幻觉”。
  2. **结构化中间产物（`ActionNode`）**：每个 `Role` 通过原子 `Action` 输出受 Schema 约束的中间文档（PRD、接口设计、文件列表、类图/时序图），而非非结构化自然语言，降低跨阶段交接歧义。
  3. **共享消息池与环境（`Environment` + Shared Message Pool）**：采用发布-订阅通信模式，角色按订阅标签被动监听相关消息，消除点对点硬编码调用。
  4. **可执行反馈（Executable Feedback）**：工程师角色在生成代码后运行本地测试，将报错栈回喂自身迭代修复，直至通过或触发重试上限。
- **工程依赖画像**：使用传统 `setup.py` + `requirements.txt`（仓库根目录无 `pyproject.toml`），强依赖 `openai`、`anthropic`、`tiktoken`、`pydantic`、`pandas`、`numpy`、`faiss-cpu`、`qdrant-client`、`lancedb`、`aiohttp`、`tenacity`、`loguru` 等重栈，且 `setup.py` 限定 Python 版本为 `>=3.9, <3.12`，与 Synapse 的 Python 3.12 零依赖栈直接冲突。

### 1.2 OpenHands（EventStream 状态机与容器/微沙箱隔离）

- **官方仓库**：`https://github.com/All-Hands-AI/OpenHands`（已迁移/托管于 `https://github.com/OpenHands/OpenHands`，前身为 OpenDevin）
- **核验论文**：Xingyao Wang, Boxuan Li, Yufan Song, Frank F. Xu, Xiangru Tang, Mingchen Zhuge, Jiayi Pan, Yueqi Song, Bowen Li, ..., Graham Neubig 等 (2024/2025). *OpenHands: An Open Platform for AI Software Developers as Generalist Agents*. **arXiv:2407.16741**（2024 年 7 月 23 日发布，**ICLR 2025**）。
- **许可证**：**Open-Core 双轨**——开源核心平台（`OpenHands/OpenHands`、Agent 逻辑与 Software Agent SDK）为 **MIT License**；企业版组件（`OpenHands/enterprise` 及云端企业后端，含 RBAC、SAML/SSO、审计追踪等）采用 **PolyForm Free Trial License**（源码可用但非 OSI 开源，限制每年 30 天评估期）。
- **核心架构机制**：
  1. **不可变追加式 `EventStream`**：作为会话级单一事实来源（Single Source of Truth），将用户输入、代理决策动作（`Action`，如 `CmdRunAction`、`FileWriteAction`）与环境回执（`Observation`）统一建模为有序事件流；`AgentController`、运行时与前端 WebSocket 均通过订阅解耦，天然支持实时追踪、调试与回放。
  2. **控制面与执行面解耦**：`App` 侧 `AgentController` 仅产出抽象 `Action`，不直接触碰宿主机文件系统或 Shell；由 `Runtime` 拦截并转发执行。
  3. **容器与微沙箱隔离**：默认 `DockerRuntime` 通过宿主机 Docker 守护进程（`docker.sock`）为每个会话动态拉起一次性 Runtime 容器，并在容器内运行基于 FastAPI 的 **Action Execution Server** 接收 HTTP 指令执行测试与文件编辑；另可插拔 `E2B`（云端微虚拟机）、`Modal`（Serverless 容器）、`RemoteRuntime` 以及无隔离的 `LocalRuntime`。
- **工程依赖画像**：基于 `pyproject.toml`，强依赖 `fastapi`、`litellm`、Docker Daemon、数 GB 级 Runtime 镜像与前端服务链，运行形态为重型平台而非嵌入式本机任务引擎。

---

## 2. 与 Synapse V2.1 现有代码库的逐模块技术对照

Synapse V2.1 的设计目标是 **本机优先（`LOCAL_FIRST`）、低资源消耗、可验证、可复现的工程任务队列与求解引擎**（面向 16K 上下文左右的本地小模型如 `neutrino-2` + 异步 CPU 分类器 Jev + 宿主高阶 AI 协同）。下表将其与两大框架逐维度对齐：

| 架构维度 | MetaGPT | OpenHands | Synapse V2.1 现有实现（代码实证） | 差距与适配评估 |
|---|---|---|---|---|
| **规划与任务契约** | `Role`/`Action` 按 SOP 逐级生成 PRD/Design/Code 文档 | 单代理多轮自主探索，无强制静态 DAG 契约 | `engine.py`（`insert` / `import_plan` / `adrs` 表）与 `planner.py` 已实现 L0–L3 蓝图、Kahn 拓扑排序、`read_files`/`write_files`/`target_function`/`checks`/`test_command` 任务契约 | **Synapse 静态契约更严谨**；欠缺按 `kind` 强制校验输出结构化区块的轻量契约，导致上游输出仍以 5000 字符截断文本回传（`engine.py` `parent_feedback`） |
| **调度与路由** | 共享消息池按角色订阅串行/准并行触发，无本地算力与缓存亲和调度 | `AgentController` 驱动单会话同步 Action-Observation 步进循环 | `scheduler.py` CPU 侧异步预分析（不持 SQLite 锁做 I/O，3 次失败熔断 60s，置信度 `<0.55` 回退 Python 规则）；`engine.py` 支持 `single`/`pool`、`fencing_token` CAS 防过期租约、`local_only_projects` 与日预算约束 | **Synapse 显著优于框架黑盒调度**；异步预分析与 `fencing_token` 专为本地单机/异构池设计，绝不可被框架事件循环接管 |
| **上下文与缓存优化** | 每角色重复灌入长篇上游文档，对 Prefix Cache 不敏感 | 持续追加终端输出到历史流，需靠摘要器压减上下文，前缀频繁抖动 | `context_assembler.py`（AST 函数切片 + `(path, sha256)` 解析缓存 + `fit_to_context_window` 优先缩减输出上限保前缀）；`cache_manager.py`（四层稳定性 Prompt、`scope_profile` 风险门控相似缓存、7 天只读 `artifact_cache`、防饥饿亲和重排 `max_skips=3`） | **Synapse 深度贴合本地小模型 KV Cache**；引入框架的自由多轮对话会直接击穿 `compose_messages` 稳定性前缀 |
| **重试、自愈与状态追踪** | 工程师单环 Executable Feedback，缺少跨尝试进度量化与升级聚类 | 依赖 `EventStream` 完整记录 `Action`/`Observation` 因果链，便于审计与回放 | `solver.py` 已实现 9 策略阶梯、`classify_error` 确定性分类、`evaluate_progress` 进度量化与 Loop Guard、`experiences`（仅收 `passed` 经验）及去重升级工单；但 `events` 表仅作纯文本滚动日志（`EVENT_RETENTION=500`） | **求解策略优于两大框架**；但事件日志尚非结构化因果流，缺少 `cause_id` 与结构化 payload，难以像 OpenHands 那样精确回放单任务完整执行轨迹 |
| **执行隔离与质量门禁** | 默认直接写入本地工作区并执行代码，隔离最弱 | `DockerRuntime` + 容器内 FastAPI Server 强隔离；`LocalRuntime` 则零隔离 | `workspace_iso.py`（Git Worktree 隔离分支 `synapse/task-<id>`、`shell=False` 执行测试、`--no-ff` 合并失败自动 `--abort`）；`quality_gates.py`（L1 AST+写契约+`Protected Test Guard`、L2–L5 测试计数解析、`recover_workspace` 防副作用静默重放、`analyze_invalidation` 架构变更 BFS 暂停下游） | **代码变更边界与测试防篡改已很完善**；但 `workspace_iso.run_tests` 仍在宿主机进程空间执行，若运行含不可信依赖的 `test_command` 缺少进程/网络/只读文件系统边界 |

---

## 3. 为什么绝不能将重型代理框架引入 Synapse

1. **破坏纯标准库架构与运行环境兼容性**  
   Synapse V2.1 的全部核心模块（`engine.py`、`solver.py`、`context_assembler.py`、`cache_manager.py`、`scheduler.py`、`quality_gates.py`、`workspace_iso.py`）仅依赖 **Python 3.12 标准库 + SQLite WAL**，可在 Windows 本机零安装开销直接运行。MetaGPT 依赖十余个重量级科学计算/向量库且 `setup.py` 声明 `<3.12`；OpenHands 依赖 FastAPI、LiteLLM、Docker Daemon 及多 GB 容器镜像，一旦引入将彻底破坏 Synapse 的“单仓库、低门槛、离线可复现实验”定位。
2. **与 `LOCAL_FIRST` 16K 小模型及 Prefix Cache 机制根本冲突**  
   MetaGPT 的多角色文档接力动辄产生数万 Token 中间产物，在 `neutrino-2`（16384 上下文）上会直接触发 `context_overflow` 并降低有效推理占比；OpenHands 的长程 Bash 探索式交互会产生大量不可缓存的动态终端输出，与 `cache_manager.compose_messages()` 的“稳态 System 前缀 + 动态 User 后缀”及 `context_assembler.fit_to_context_window()` 的前缀零扰动预算策略背道而驰。
3. **安全与可信边界倒置**  
   Synapse 明确禁止本地模型直接修改工作区或执行未核验命令（`cache_manager.SYSTEM_PROMPT` 强约束），所有代码写入与测试验收均由受控编排层和 `quality_gates.py`（L1–L5 + Protected Test Guard）把关，且对 `local_only_projects` 强制拦截外发请求。引入全自主代理循环会绕过 `fencing_token`、`write_files` 并发冲突锁（`engine._files_conflict`）和确定性 Loop Guard，带来不可控的宿主机副作用与数据外泄风险。
4. **Windows 下容器隔离的边际成本过高**  
   OpenHands 的 `DockerRuntime` 依赖 Linux 容器与 Docker Desktop/WSL2，在 Windows 本机为短平快原子任务（毫秒级到数十秒级）逐任务启动容器及 HTTP Action Execution Server 会引入严重的冷启动和卷挂载开销；若退化为 `LocalRuntime`，则又失去任何安全收益。

---

## 4. 适配 Synapse V2.1 的三项轻量可插拔模式

坚持**“零重框架引入、纯 stdlib 可插拔接口、默认行为向后兼容”**原则，建议按以下三个具体切入点增量演进：

### 4.1 模式一：SOP 产物契约层（借鉴 MetaGPT `SOP` + `ActionNode`）

- **挂载点**：`quality_gates.py`（L1 门禁）+ `cache_manager.py`（`artifact_cache`）+ `engine.py`（`parent_feedback` 注入）
- **实现方案**：
  - 定义纯标准库的轻量输出契约表 `OUTPUT_CONTRACTS`（按 `kind` 声明可选必填章节或 JSON 块，如 `plan` 要求 `## 接口变更` / `## 风险点`，`review` 要求 `## 缺陷清单` / `## 验证建议`，`fix` 要求 `## 根因` / `## 最小补丁`），由任务字段 `output_schema`（可选，默认关闭以兼容旧任务）启用。
  - 在 `quality_gates.run_l1_gate()` 扩展可选的 `check_output_contract(output, schema)`，契约缺失直接归类为 `missing_check` 交给 `solver.py` 切策略修复，避免劣质自由文本流入下游。
  - 验收通过后，将抽取后的紧凑结构化摘要写入 `artifact_cache` 附属元信息；当下游任务通过 `parent`/`depends_on` 引用时优先注入结构化契约摘要而非截断的 5000 字符原文，降低小模型上下文占用并保持上游前缀稳定。

### 4.2 模式二：因果事件流信封（借鉴 OpenHands `EventStream`）

- **挂载点**：`solver.py`（`events` 表与 `log_event`）+ `engine.py` + `telemetry.py`
- **实现方案**：
  - 保留 SQLite 任务表与 `fencing_token` 作为权威状态机（避免重写为纯事件溯源），仅将 `solver.py` 的 `events` 表轻量升级为**类型化因果信封**：增加可空列 `kind`（`action` / `observation` / `gate` / `decision` / `state`）、`cause_id`（指向上一关联事件 ID）与 `payload`（紧凑 JSON，限 2KB，经 `telemetry.sanitize_record` 同口径脱敏）。
  - 区分 UI 滚动视图（`EVENT_RETENTION=500`）与实验归档视图：开启实验录制时按 `task_id` 导出有序事件流 JSONL，使研究者可完整复现“调度分类 $\rightarrow$ 上下文组装 $\rightarrow$ 策略尝试 $\rightarrow$ L1–L5 门禁观测 $\rightarrow$ 升级/验收”的闭环因果链，同时为 Dashboard 提供统一的增量拉取/SSE 订阅源。

### 4.3 模式三：分级沙箱边界协议（借鉴 OpenHands `Runtime` 抽象）

- **挂载点**：`workspace_iso.py` + `quality_gates.py`（`run_test_gate`）
- **实现方案**：
  - 在 `workspace_iso.py` 抽离 4 方法纯 Python `Protocol`：`SandboxRunner.prepare(repo, task_id)`、`exec(argv, cwd, timeout, env)`、`changed_files(wt)`、`cleanup(repo, task_id)`，使 `quality_gates.run_test_gate()` 通过可配置 Runner 执行测试而不再硬编码单一调用。
  - **Tier 0（默认，零依赖）**：保留现有 `GitWorktreeRunner`（`shell=False` + Git Worktree 隔离 + `write_files` 写契约），补充最小环境变量白名单（屏蔽宿主 API Key/敏感变量传入测试子进程）与超时进程树终止（Windows `taskkill /T /F` / Job Object 限额）。
  - **Tier 1（高风险可选插件）**：仅当任务标记 `risk=high/critical` 或 `sandbox="docker"` 且本机检测到 Docker CLI 时，通过极简 `DockerCliRunner` 以一次性命令 `docker run --rm --network=none --read-only -v <wt>:/work:ro` 运行只读验证或受限测试——彻底省去 OpenHands 的常驻容器与 FastAPI Action Execution Server，做到“按需强隔离、平时零开销”。

---

## 5. 许可证与开源合规备注

| 项目 | 仓库地址 | 许可证 | 合规边界与 Synapse 采纳原则 |
|---|---|---|---|
| **MetaGPT** | `https://github.com/FoundationAgents/MetaGPT` | **MIT License** | 允许商用与再分发；但 Synapse 仅借鉴“SOP 分阶段 + 结构化产物契约”设计理念，不复制源码、不引入依赖，无许可证传染或版本兼容风险。 |
| **OpenHands（Core）** | `https://github.com/OpenHands/OpenHands`（原 `All-Hands-AI/OpenHands`） | **MIT License** | 核心 EventStream 与 Runtime 解耦思想可自由参考；Synapse 坚持基于纯 Python 标准库自研轻量信封与 `SandboxRunner` 接口。 |
| **OpenHands（Enterprise）** | `OpenHands/enterprise` 及企业后端组件 | **PolyForm Free Trial License** | **非 OSI 开源许可**（仅限每年 30 天评估）。**合规红线**：严禁查看、抄录、移植或依赖其任何企业版代码（RBAC/SSO/审计等）；如 Synapse 未来需要权限或审计能力，必须完全独立设计和实现。 |
