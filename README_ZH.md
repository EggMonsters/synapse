<div align="center">

# Synapse

**面向异构 AI 算力的异步任务调度框架**

*高端模型先拆好任务，存入持久化任务池。小模型在后台逐项执行，主代理稍后回来验收。*

[English](README.md) · [简体中文](README_ZH.md)

[![CI](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml/badge.svg)](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-brightgreen)
![SQLite WAL](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

</div>

---

## 多给小模型一些时间，能省下多少高端算力？

软件开发是 Synapse 的第一个实验场景。假设你明早才需要一份代码审查报告，今晚就可以让高端模型列出要检查的模块和验收条件。只要 Synapse 服务和执行模型保持在线，本机小模型就能继续审查各个模块，规划模型可以离线。

**研究假设**是，允许低成本模型运行更久，有机会在达到相同验收标准的前提下，减少高端模型的调用和总成本。关键在于把规划和执行安排在不同时间。重试、等待和返工都可能抵消节省的费用。

[快速上手](#60-秒快速上手) · [实验与研究问题](#实验回答了哪些问题) · [架构参考](#详细说明与架构参考)

## 任务池如何连接规划与执行？

1. **规划入队。** 主代理把需求拆成可独立验收的任务，写明依赖关系，通过 `submit` 逐项提交，或用 `plan import` 批量导入蓝图。Synapse 把任务和状态写入 SQLite。
2. **后台执行。** 调度器按优先级、依赖和可用预算派发就绪任务。独立审查可以并行进行。若汇总任务依赖两份审查结果，就要等两项都通过验收（`passed`）才能开始。
3. **返回验收。** 主代理检查结果、应用选中的改动并运行可信测试。遇到失败时，可以重试、调整任务或请求主代理介入。

下图展示单个任务从入队到验收的路径。

![Synapse 七步任务流程。只读任务命中缓存可跳过生成，结果仍需审查。失败后可换策略重试或向主代理求助。](docs/workflow-zh.svg)

**调度与优化。** 默认由 Python 规则分类。可在「模型与 API」中将 Jev 或 Chat 端点「设为决策」，异步预判任务类型，超时时回退到规则。提取相关代码片段可以缩短输入，稳定的提示词前缀有助于复用模型的 KV 缓存。命中已验收的只读结果缓存时可跳过生成，仍需审查结果。

> [!NOTE]
> **持久化的边界。** 重启后队列和历史记录仍在，中断时处于 `running` 的任务会标为 `failed`，需重新尝试。用 `plan buffer` 查看就绪任务数。默认少于 3 项时，运行 `plan replenish` 会创建或复用补充规划请求，目标为 10 项。主代理仍需提供并导入下一批任务。

## 实验回答了哪些问题？

[EXP-001](docs/EXP_001_002_REPORT.md) 最接近核心假设。实验用 `deepseek-flash` 代表高端模型，在同一个五模块工程上比较了两种执行方式。

| 执行方式 | 云端调用 | 云端 token | 总耗时 | 通过测试 |
| :--- | ---: | ---: | ---: | ---: |
| 云端规划、编码和修复 | 14 次 | 73,859 | 359.25 秒 | 7/18 |
| 云端规划，本机执行，困难任务交回云端 | 5 次（1 次规划、4 次求助） | 21,953 | 1,309.22 秒 | 10/18 |

本机模型独立完成了 5 个模块中的 3 个。两组都未通过全部测试。云端对照组的 13 次编码与修复调用中有 8 次触及 4,096 token 上限，混合组的耗时包含一次 620 秒的云端超时。仅凭这一次对照，仍无法判断达到相同质量时能节省多少总成本。

| 研究问题 | 实验与发现 | 还需要考虑什么？ |
| :--- | :--- | :--- |
| 哪些任务值得拆分？ | [EXP-003](docs/EXP_003_ABLATION_REPORT.md) 在同一个三模块工程上重复测试，拆分后 16/16 轮全通，整题执行为 3/16。[EXP-004-L](docs/EXP_004_L_REPORT.md) 把任务扩展到 20 题后，本机固定拆分在 4,096 和 8,192 token 上限下分别少通过 4 题和 3 题。 | 减少截断有帮助，跨模块协调也会引入新的失败。 |
| 分类更准能改善交付吗？ | [EXP-002](docs/EXP_001_002_REPORT.md) 中，异步 Jev 将分类正确数从 2/10 提高到 9/10。两组均通过 10 题，总耗时从 201.24 秒增至 214.66 秒。 | 还要看最终通过率、决策耗时和超时回退。 |
| 规划和缓存能省多少费用？ | [EXP-003-DS](docs/EXP_003_DEEPSEEK_REPORT.md) 用同一云端模型跑一个工程，两组均通过 18/18 项测试。规划拆分组估算费用低约 20%，主要来自输出 token 减少。 | [EXP-004](docs/EXP_004_REPORT.md) 的云端固定拆分反而贵了 34%。缓存命中率只能解释部分成本。 |
| 连续变更能保持质量吗？ | [EXP-005](docs/EXP_005_REPORT.md) 在三个真实仓库上比较两种策略。与优化单代理相比，候选策略在云端多通过 2 个工作流，在本机多通过 1 个，但本机耗时增加了 21.7%。 | 云端与本机分别测试，每层只有 12 对，未直接测量跨模型接力的收益。 |

### EXP-005 · 连续两次变更的交付质量

[实验协议](docs/EXP_005_PROTOCOL.md) · [准备报告](docs/EXP_005_PREPARATION.md) · [双层实证报告（云端 + 本机）](docs/EXP_005_REPORT.md)

**两层结果明显分化，整体增益有限且边界清晰。** 我们在 3 个未参与调参的真实开源 Python 仓库（`python-dotenv`、`python-semver`、`Click`）上构造了 12 个两阶段连续变更场景，在加固 Docker 沙箱（`python:3.12`）内对比优化单代理（**A**）与关闭静态拆单的 Synapse 候选策略（**B**，分层提示词、公开只读审查与跨文件原子补丁）。

下表按**两阶段均通过公开、隐藏与基线回归测试的工作流数**计分（自动评分；独立匿名盲审待完成）。

| 模型层（每层 12 对） | A · 优化单代理 | B · Synapse 候选策略 | B 胜 / 平 / 负（双败） | 总耗时（A → B） | 估算费用与 KV 缓存 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| DeepSeek Flash（云端） | 6/12（50.0%） | **8/12（66.7%）** | 4 / 6 / 2（2），`p = 0.6875` | 926.9s → 905.8s（**−2.3%**） | `$0.3071` → `$0.2764`（**−10.0%**）；KV 命中 4.25% → **58.89%** |
| Neutrino-2 + Jev（本机） | 6/12（50.0%） | 7/12（58.3%） | 1 / 11 / 0（5），`p = 1.0` | 3,014.6s → 3,667.5s（**+21.7%**） | `$0.00` API；KV 命中 0.00% → 0.00% |

- **成本与回归。** 云端 B 组的 KV 命中率提高，按高峰费率估算的总费用下降 **10.0%**，每个成功工作流的费用下降 **32.5%**。两层均未观察到新增的第二阶段回归。多项策略同时变化，无法单独量化各自的贡献。
- **本轮未验证的部分**：两层 B 组合计 48 个阶段中，重复失败独立诊断触发 **0 次**、只读审查缓存命中 **0 次**（过期命中 0 次），本轮表现不能归功于这两项机制。
- **本机耗时。** CPU 上的 `JevK5-4B` 处理长输入时，**40/40** 次调用均超过 5 秒并回退到规则，合计耗时约 202 秒。本机 B 组的模型推理时间还增加了约 487 秒，其中 14 次修复采用 `effort=high`。

### EXP-004 · 什么时候值得拆单？

[实验协议](docs/EXP_004_PROTOCOL.md) · [云端报告](docs/EXP_004_REPORT.md) · [本机报告（EXP-004-L）](docs/EXP_004_L_REPORT.md)

**建议先用单代理跑出基准，再用自己的任务衡量拆单收益。** 本轮实验中，按模块固定拆单在较低输出上限下减少了截断，但增加了调用次数，本机模型通过的题目也更少。

下表按**通过全部隐藏测试的交付次数**计分。云端在同一批 20 题上跑了两轮，本机每个上限各跑一轮。输出上限按单次请求计算。

| 执行模型与输出上限 | 优化单代理 | 固定模块拆单 | 拆单后的变化 |
| :--- | :--- | :--- | :--- |
| DeepSeek Flash · 16,384 | 32/40（80%） | 33/40（82.5%） | 按高峰费率估算，总费用增加 **34%**（`$0.3979` → `$0.5333`） |
| Neutrino-2 · 4,096 | 13/20（65%） | 9/20（45%） | 截断从 12 次降至 1 次，总耗时增加 **56.6%** |
| Neutrino-2 · 8,192 | 13/20（65%） | 10/20（50%） | 两组均无截断。调用从 27 次增至 79 次，总耗时增加 **78%** |

建议在同一行内比较两种策略。云端通过率相差 +2.5 个百分点，95% 配对重采样区间为 −7.5 至 +12.5 个百分点。本机上限为 8,192 时，拆单组 1 胜、15 平、4 负。样本较小，尚难判断普遍效果。云端与本机的输出上限、执行环境和 C16 测试版本也有差异。

- **任务分类**　在 50 题中，Python 规则、Jev 原始预测和加入规则回退后的分类正确数分别为 30、43 和 41。评估分类收益时还要看最终交付是否通过。
- **前缀缓存**　把共享材料放到问题前面后，跨任务输入 token 命中率在云端从 5.23% 升至 88.83%，本机从 2.47% 升至 2.51%。实际延迟收益需要在目标引擎上测量。
- **只读结果复用**　本机开启结果缓存后，Jev 组的三问合计平均耗时比规则组少 1.19%，区间跨零。本轮只检查了回答是否非空，复用答案的正确性仍待验证。

### 还要怎样验证核心假设？

下一步可在同一批任务上比较四种方式，包括高端模型独立执行、小模型独立执行、高端模型一次规划后由小模型执行，以及按需滚动规划并由小模型持续执行。先固定验收标准，再逐步放宽小模型的运行时限，比较通过率、高端模型调用次数与 token、总耗时、人工介入次数和每次成功交付的成本。成本应计入本机运行、重试和升级求助。

**长期无人值守运行仍待验证。** 还需测试自动唤醒规划模型、导入新任务、服务重启和模型掉线后的恢复，并检查长时间运行是否出现任务遗漏或重复执行。

<details>
<summary><strong>历史实验所用模型规格与硬件环境</strong></summary>

*Synapse 本身不绑定任何特定模型或远端地址，新安装默认留空。*

- **本机执行模型（`neutrino-2`）** 使用 RTX 4060 Laptop GPU（8 GB 显存）、16K 上下文和 4-bit Fermion-KV。EXP-003 的单次输出上限为 4,096 token，EXP-004-L 分别测试 4,096 和 8,192 token，并在 WSL2 Debian 13 的 Docker 沙箱中执行生成的代码。
- **本机决策模型（`JevK5-4B`）**：`jevk5-4b-v0.3-q5_k_m`（基于 **`Qwen3.5-4B`** 微调的 Apache-2.0 开源 System One 决策模型，`Q5_K_M` 量化，CPU 运行 `/v1/systemone`，单次前向直出校准概率分布、零生成 Token）。
- **云端对照模型（`deepseek-flash`）**：DeepSeek 官方 API 文档（`api-docs.deepseek.com`）中 **`DeepSeek-V4.1-Flash`**（`DeepSeek-V4.1-Flash-1214`，`https://api.deepseek.com/v1`）的正式模型 ID；计价按 2026-12-29 官方口径（高峰期缓存命中 `$0.006/1M`、未命中 `$0.30/1M`、输出 `$1.20/1M`，低谷期 5 折）。

</details>

---

## 60 秒快速上手

### 环境要求
- **Python 3.10+**（推荐 3.12，**无需 `pip install` 任何包**）
- **Git**（用于并行任务 Worktree 隔离与安全合并）
- **任意 OpenAI 兼容 `/v1` 推理服务**：本地（Ollama / llama.cpp / vLLM / LM Studio / Neutrino 等）或云端 API 均可。决策分类端点（Chat 或 Jev `/v1/systemone`）为可选项，新安装默认使用纯 Python 规则分类，零额外配置即可跑通。

### 1. 克隆并跑通单元测试

```bash
git clone https://github.com/EggMonsters/synapse.git
cd synapse
python -m unittest discover -s tests -t .
```

### 2. 启动本机控制台

```bash
python -X utf8 synapse.py serve --open
```

> Windows 用户可直接双击根目录的 `start-synapse.cmd`。服务仅监听 `http://127.0.0.1:8787/`，运行 `python synapse.py stop` 即可停止。

### 3. 配置你的第一个模型端点

1. 在左侧进入 **「模型与 API」**，填写端点名称和以 `/v1` 结尾的地址（如 Ollama 的 `http://127.0.0.1:11434/v1` 或任意云端 API）。
2. 点 **「获取模型」**（单模型自动填入，多模型下拉选择；不支持 `/models` 的服务可手填模型 ID），点 **「测试」** 确认连通，保存后点 **「设为主生成」**。
3. **API 密钥安全**：Windows 可在面板直接填入，自动使用系统 **DPAPI** 按当前用户加密存储；Linux / macOS（或跨平台部署）请在服务端环境变量设置一对 `SYNAPSE_KEY_WORK` 与 `SYNAPSE_KEY_WORK_URL`（必须等于完整 Base URL），面板中只填 `SYNAPSE_KEY_WORK`，数据库不落明文密钥。

### 4. 在终端或编程代理中委派任务

在 Synapse 仓库根目录提交两项独立审查。省略 `--wait`，命令在任务入队后就会返回。保持服务和执行模型运行，即可关闭提交任务的终端，稍后回来查看结果。

```bash
python synapse.py status --brief --limit 3
python synapse.py submit "检查领取任务时如何处理依赖" --kind review --file synapse_core/execution/executor.py --target-fn claim
python synapse.py submit "审查取消和重试行为" --kind review --file synapse_core/core/lifecycle.py --target-fn _action_cancel --target-fn _action_retry
```

将下面的 `12` 和 `13` 换成提交时返回的编号。对照源码核实每条建议，应用改动后先运行可信测试再验收。

```bash
python synapse.py show 12
python synapse.py show 13
```

使用 `approve` 或 `reject` 并通过 `-e` 记录审核依据，也可以用 `verify` 执行可信测试命令。在其他项目目录下使用时，传入 `synapse.py` 的完整路径和目标项目的文件。编程代理可接入 [Synapse 技能](skills/synapse/SKILL.md)。

---

## 适合谁用？

- **有本地显卡的开发者**：让小模型在后台处理边界清晰的编码、修复、审查和文档任务，稍后集中验收。
- **重度使用高阶编程代理的用户**：让 Codex / Claude Code / Antigravity 当架构师与验收官，Synapse 负责把大量子任务派发给异构 Worker 池。
- **AI 工程与路由研究者**：开箱运行隔离可控的多架构消融实验（`direct` / `rules` / `jev_only` / `sync` / `async`），自带 8 维脱敏遥测。

---

## 详细说明与架构参考

### 系统架构

```mermaid
flowchart TD
    Host["宿主代理 / CLI (synapse.py -> synapse_core/cli)"] --> HTTP["本机同源 HTTP 服务 (synapse_core/web :8787)"]
    WebUI["零构建浏览器面板 (web/*)"] --> HTTP
    HTTP --> Svc["统一业务门面 TaskService (synapse_core/core/service.py)"]
    HTTP --> Eng["核心协调器 Engine (synapse_core/core/engine.py)"]
    Svc --> Eng
    Eng --> Life["状态流转 TaskLifecycle (core/lifecycle.py)"]
    Eng --> Exec["执行管线 TaskExecutor (execution/executor.py)"]
    Eng --> Sched["调度与 Worker 池 (scheduling/*)"]
    Eng --> Repo["SQLite 与任务仓储 (storage/*)"]
    Eng --> Ver["验收与 L1-L5 门禁 (verification/*)"]
    Eng --> Tel["异步遥测与离线研究 (telemetry/*)"]
    Exec --> Prov["模型适配、用量与 DPAPI/环境变量密钥 (providers/*)"]
    Exec --> Ctx["AST 上下文、窗口适配与本机记忆 (context/*)"]
    Exec --> Cache["分层前缀、决策与结果缓存 (cache/*)"]
    Exec --> Solv["多策略 Solver 与 L0-L3 蓝图 (solver/*)"]
    Ver --> Iso["Git Worktree 隔离 (execution/worktree.py)"]
    Repo --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
```

### 核心能力一览

| 核心模块 | 对应源码（`synapse_core/`） | 解决什么问题 |
| :--- | :--- | :--- |
| **策略模式与异构 Worker 池** | `providers/`, `scheduling/worker_pool.py`, `core/engine.py` | 支持 `LOCAL_FIRST`（默认）/ `BALANCED` / `FAST` 三策略与 `single` / `pool` 并发池；每 Worker 独立并发数、超时、日 Token 预算、上下文上限与 3 错 60 秒熔断。 |
| **L0–L3 工程蓝图与 DAG 调度** | `solver/planner.py`, `storage/task_repository.py`, `core/engine.py` | Kahn 拓扑校验与环检测、读写/写写文件冲突锁、前置依赖门控、滚动视野缓冲区与去重补料。 |
| **三层缓存与亲和队列** | `cache/`, `context/prompt_builder.py` | ① 分层稳定 Prompt 前缀最大化 KV/Context Cache；② 精确 + 风险受控相似两级决策缓存；③ 已验收只读任务（`plan`/`review`/`docs`）7 天内容寻址结果缓存（含磁盘源码指纹失效校验）；④ 缓存亲和调度 + 防饥饿保护（最多跳过 3 次）。 |
| **AST 精准上下文与窗口适配** | `context/assembler.py`, `context/budget.py` | 支持 `path:start-end` 行切片与 `--target-fn` Python AST 提取（保留导入、骨架与目标符号，SHA-256 缓存），调用前按 Worker 上下文窗口自动裁剪。 |
| **多策略 Solver 与循环保护** | `solver/` | 9 种求解策略、11 类确定性错误分类、Progress Detector、Loop Guard、已验收经验沉淀，以及按指纹聚类的求助工单。 |
| **L1–L5 质量门禁与 Worktree 隔离** | `verification/gates.py`, `verification/service.py`, `execution/worktree.py` | 独立 `.synapse/worktrees/task-<id>` 分支、写文件契约校验、受保护测试防篡改守卫（Protected Test Guard）、`--no-ff` 安全合并与中断任务恢复。 |
| **遥测、离线研究与独立基础库** | `telemetry/`, `verification/{security,code_health}.py`, `storage/backup.py` | 三态分离的 8 维非阻塞遥测、HTTP/任务 APM、100% 离线脱敏 ZIP 实验包与隔离 `Research Mode`，以及可复用的安全检查、代码健康扫描与 SQLite 热备份基础库。 |

---

<details>
<summary><strong>环境变量、项目记忆与跨平台说明</strong></summary>

| 环境变量 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `SYNAPSE_PORT` | 本机 HTTP 服务监听端口 | `8787` |
| `SYNAPSE_DATA` | SQLite 数据库、锁与 Worktree 存储目录 | `./.synapse` |
| `SYNAPSE_MODEL_URL` | 内置生成端点的 Base URL | 空 |
| `SYNAPSE_MODEL` | 生成模型 ID（仅 1 个模型时自动选择） | 空 |
| `SYNAPSE_REASONING_EFFORT` | 内置端点明确支持 `reasoning_effort` 时设为 `1` | 新安装为 `0` |
| `SYNAPSE_JEV_URL` | 可选 Jev 决策服务地址（需在面板启用） | 空 |

- **项目记忆**：自定义回环端点默认不附加历史摘要；确认不会转推到外部后，可在端点设置中手动勾选「允许附加同项目验收历史」（非回环端点不可启用）。
- **跨平台说明**：Windows / Linux / macOS 均可直接运行。其中系统 CPU/内存硬件采样（`perf_monitor.py`）与 DPAPI 加密为 Windows 原生能力；在 Linux / macOS 上会自动优雅降级（硬件指标返回 `null`，密钥改用 `SYNAPSE_KEY_*` 环境变量）。

</details>

<details>
<summary><strong>进阶 CLI 与实验复现命令</strong></summary>

```bash
# Git Worktree 隔离开发与安全合并
python synapse.py worktree create 13
python synapse.py worktree test 13 -- python -m unittest
python synapse.py worktree merge 13
python synapse.py worktree clean 13

# 导入示例蓝图会将任务加入执行队列，可能产生模型费用
python synapse.py plan import benchmarks/standard_suite.json
python synapse.py plan buffer --project synapse-standard-bench-v1
# 低于阈值时记录补充规划请求，之后由主代理导入新蓝图
python synapse.py plan replenish --project synapse-standard-bench-v1
python synapse.py plan list --project synapse-standard-bench-v1

# 8 维遥测分析与 CSV 导出
python synapse.py analytics
python synapse.py analytics --export csv

# Alpha 脱敏实验包导出与离线 Research Mode 合并分析
python synapse.py alpha preview --incremental
python synapse.py alpha export --incremental --out batch.zip
python synapse.py research import batch.zip
python synapse.py research analyze

# 隔离基准对照与全因子消融实验
# 通过 python synapse.py status --brief --limit 3 或本机 /api/providers 查看端点 ID
python -m experiments.benchmarks.compare --cache
python -m experiments.benchmarks.compare --ablation --quick
python -m experiments.benchmarks.pilot_level1 --worker <LOCAL_ID>
python -m experiments.exp003.ablation --worker <LOCAL_ID> --judge <JUDGE_ID>
# EXP-004 离线检查题库和缓存失效逻辑，不调用模型
python -m experiments.exp004.runner --gate0
# EXP-005 离线预检与 dry-run（不调用模型）
python -m experiments.exp005.preflight --root .synapse/exp005
python -m experiments.exp005.runner --layer cloud --pairs 4
# 云端对照实验会产生实际 API 调用；请先复制 benchmarks/pricing.example.json 填写实际单价
python -m experiments.exp003.deepseek --provider <CONTROL_ID> --pricing my-pricing.json
```

</details>

<details>
<summary><strong>完整项目结构</strong></summary>

```text
synapse/
├── synapse.py                    # 轻量化 CLI 与本机 HTTP 启动入口
├── pyproject.toml                # 项目元数据与包声明（零第三方运行时依赖）
├── synapse_core/                 # 生产核心框架（对 experiments/ 零反向依赖）
│   ├── common/                   # 共享纯标准库工具（时间、JSON、回环校验、路径、文本、SQLite）
│   ├── core/                     # Engine 协调器、TaskLifecycle 状态流转与 TaskService 统一门面
│   ├── storage/                  # SQLite WAL 建表与迁移、TaskRepository 仓储、热备份
│   ├── providers/                # HTTP 传输、UsageInfo 解析、模型发现、Chat/Jev 适配与 DPAPI/环境变量配置
│   ├── context/                  # AST 上下文切片、动态窗口预算适配、本机记忆、分层 Prompt 构建
│   ├── cache/                    # 前缀哈希、磁盘指纹、决策缓存、只读结果缓存、缓存亲和调度
│   ├── scheduling/               # 规则路由、Jev 分类器、熔断器、异步 Scheduler、WorkerPool 打分
│   ├── solver/                   # 9 策略、11 错误分类、Loop Guard、经验库、求助聚类与 L0-L3 蓝图规划
│   ├── execution/                # 分阶段 TaskExecutor 与 Git Worktree 隔离管理
│   ├── verification/             # VerificationService、L1-L5 门禁与恢复、内置评估 Lab、安全与代码健康库
│   ├── telemetry/                # 异步 TelemetryCollector、8 维分析、APM 监控、Alpha/Research 离线存储
│   ├── cli/                      # 纯 stdlib JSON CLI 客户端与输出脱敏
│   └── web/                      # 单实例锁、HTTP 路由分发与 LocalServer
├── experiments/                  # 独立隔离的实证实验与基准执行器（EXP-001..005）
│   ├── common/                   # 实验共享基建（端点、计价、CostTracker、检查点续跑、沙箱、GPU 遥测、统计）
│   ├── benchmarks/               # 多模式对照基准与 Level-1 试点
│   ├── exp001_002/               # EXP-001 与 EXP-002 对照实验执行器
│   ├── exp003/                   # EXP-003 2x2x2 消融与同模型 DeepSeek 成本对照
│   ├── exp004/                   # EXP-004 Gate-0 验证器、R/K/J 试点、C/DS 交付脚手架与 CLI
│   └── exp005/                   # EXP-005 冻结配对策略、预检、AST 上下文/补丁器、Docker 评测与执行器
├── web/                          # 零构建浏览器控制台（HTML/CSS/Vanilla JS）
├── benchmarks/                   # 标准化基准集、EXP-004/005 冻结题库包与计价模板
├── docs/                         # 架构指南、重构审计与报告、指标规范及 EXP-001..005 报告
├── skills/synapse/SKILL.md       # 宿主编程代理（Codex / AGY）协同技能说明
└── tests/                        # 分层测试套件（unit / integration / regression / experiments）
```

</details>

---

## 文档与实验报告索引

- **架构与重构**：[最新架构指南](docs/ARCHITECTURE.md) · [全项目重构报告](docs/REFACTOR_REPORT.md) · [架构与技术债审计](docs/REFACTOR_AUDIT.md) · [V2.1 历史归档手册](docs/V2_ARCHITECTURE.md) · [遥测数据与指标规范](docs/METRICS_SPEC.md) · [研究审计](docs/RESEARCH_AUDIT.md)
- **EXP-004**　[实验协议](docs/EXP_004_PROTOCOL.md) · [DeepSeek Flash 云端报告](docs/EXP_004_REPORT.md) · [Neutrino-2 本机报告（EXP-004-L）](docs/EXP_004_L_REPORT.md)
- **早期实验报告**：[EXP-001/002 报告](docs/EXP_001_002_REPORT.md) · [EXP-003 2×2×2 全因子消融](docs/EXP_003_ABLATION_REPORT.md) · [EXP-003 异常与改进清单](docs/EXP_003_ANOMALIES_AND_IMPROVEMENTS.md) · [EXP-003 同模型成本对照](docs/EXP_003_DEEPSEEK_REPORT.md)
- **基准与集成**：[标准化基准任务集](benchmarks/README.md) · [计价模板](benchmarks/pricing.example.json) · [Alpha 测试与离线研究指南](docs/ALPHA_TESTING_GUIDE.md) · [宿主代理 Skill 规范](skills/synapse/SKILL.md)

---

## 安全与隐私底线

- **默认纯本机运行**：HTTP 控制台仅绑定 `127.0.0.1`，带同源校验与严格 CSP，绝不主动外发任务或遥测数据。
- **敏感项目隔离**：可将敏感仓库加入 `local_only_projects`，强制禁止外发至任何远端 API。
- **运行数据零污染**：所有运行期数据库、锁文件与临时 Worktree 均保存在 `.synapse/`（已列入 `.gitignore`）。

---

## 欢迎参与与反馈

项目正处于开源冷启动阶段，每一条反馈都非常宝贵：
- **花 5 分钟跑一下**：接上你的 Ollama / llama.cpp 或任意 OpenAI 兼容接口，遇到任何报错欢迎直接提 Issue。
- **晒一份你的实测数据**：欢迎用仓库的 Benchmark Issue 模板分享不同显卡/模型下的实测对比。
- **一起打磨代码**：无论是修复 Bug、精简长函数、还是完善英文 UI/文档，都非常欢迎 PR（参见 [CONTRIBUTING.md](CONTRIBUTING.md)）。
- 如果这套思路或实验数据对你有启发，顺手点个 **Star** 就能帮更多人看到它！

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
