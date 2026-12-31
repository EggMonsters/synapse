<div align="center">

# Synapse

**纯 Python 标准库构建的本机优先（Local-First）AI 工程任务控制器与多模型编排框架**

*让高阶编程代理专注规划与验收——把原子编码、修复、审查与文档子任务，交给本机或低成本模型在前缀缓存、Git Worktree 隔离与五级质量门禁下稳定完成。*

[English](README.md) · [简体中文](README_ZH.md)

[![CI](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml/badge.svg)](https://github.com/EggMonsters/synapse/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-brightgreen)
![SQLite WAL](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

</div>

---

## Synapse 如何处理一个任务？

主代理拆分需求并负责验收，Synapse 根据依赖和预算安排任务，执行模型起草代码或文档。沿中间的箭头读主流程，左侧是决策模型与缓存复用，右侧是失败后的处理路径。

![Synapse 七步任务流程。只读任务命中缓存可跳过生成，结果仍需审查。失败后可换策略重试或向主代理求助。](docs/workflow-zh.svg)

> [!TIP]
> **强烈推荐接入决策模型**，尤其是你习惯用自然语言描述需求、不手动指定任务类型时。在 [EXP-002](docs/EXP_001_002_REPORT.md) 的 10 个无明显关键词的任务中，纯 Python 规则正确分类了 **2 个**，接入 JevK5 异步预判后正确分类了 **9 个**。两组最终均通过全部 10 个任务的验收。
>
> 在「模型与 API」中添加 Jev 或 Chat 端点，点击「设为决策」即可启用异步预判（`async`）。未配置或预判超时时，Synapse 使用 Python 规则。

---

## 实测结果总览

### EXP-005 · 连续两次真实仓库变更，Synapse 有多少用？

[实验协议](docs/EXP_005_PROTOCOL.md) · [准备报告](docs/EXP_005_PREPARATION.md) · [双层实证报告（云端 + 本机）](docs/EXP_005_REPORT.md)

**两层结果明显分化，整体增益有限且边界清晰。** 我们在 3 个未参与调参的真实开源 Python 仓库（`python-dotenv`、`python-semver`、`Click`）上构造了 12 个两阶段连续变更场景，在加固 Docker 沙箱（`python:3.12`）内对比优化单代理（**A**）与关闭静态拆单的 Synapse 候选策略（**B**，分层提示词、公开只读审查与跨文件原子补丁）。

下表按**两阶段均通过公开、隐藏与基线回归测试的工作流数**计分（自动评分；独立匿名盲审待完成）。

| 模型层（每层 12 对） | A · 优化单代理 | B · Synapse 候选策略 | B 胜 / 平 / 负（双败） | 总耗时（A → B） | 估算费用与 KV 缓存 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| DeepSeek Flash（云端） | 6/12（50.0%） | **8/12（66.7%）** | 4 / 6 / 2（2），`p = 0.6875` | 926.9s → 905.8s（**−2.3%**） | `$0.3071` → `$0.2764`（**−10.0%**）；KV 命中 4.25% → **58.89%** |
| Neutrino-2 + Jev（本机） | 6/12（50.0%） | 7/12（58.3%） | 1 / 11 / 0（5），`p = 1.0` | 3,014.6s → 3,667.5s（**+21.7%**） | `$0.00` API；KV 命中 0.00% → 0.00% |

- **确实起作用的部分**：取消静态单文件拆单后消除了 EXP-004 本机大滑坡；分层提示词在云端稳定复用 KV 缓存，使估算峰值账单净降 **10.0%**（单次成功成本降 **32.5%**），两层均未新增阶段 2 回归。
- **本轮未验证的部分**：两层 B 组合计 48 个阶段中，重复失败独立诊断触发 **0 次**、只读审查缓存命中 **0 次**（过期命中 0 次），本轮表现不能归功于这两项机制。
- **本机层拖后腿的原因**：把 1,600 字长提示词送入 CPU `JevK5-4B` 导致 **40/40** 全撞 5 秒超时（白耗 202 秒回退规则），叠加本机修复升档 `effort=high` 多花 487 秒，最终耗时增加 21.7%，未达本机扩样门槛。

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

### 早期实验

| 实验 | 观测结果 | 适用范围 |
| :--- | :--- | :--- |
| [EXP-001 · 本机分担任务](docs/EXP_001_002_REPORT.md) | 云端调用从 14 次降至 5 次。 | 单个五模块工程，两组分别通过 7/18 和 10/18 项测试。 |
| [EXP-002 · 任务分类](docs/EXP_001_002_REPORT.md) | 接入异步 Jev 后，分类正确数从 2/10 升至 9/10。 | 两组最终均通过全部 10 题，总耗时从 201.24 秒增至 214.66 秒。 |
| [EXP-003 · 消融实验](docs/EXP_003_ABLATION_REPORT.md) | 拆单组 16/16 轮通过全部测试，未拆单组为 3/16 轮。 | 32 轮均使用同一个三模块工程和相同的 14 项测试。 |
| [EXP-003-DS · 云端成本](docs/EXP_003_DEEPSEEK_REPORT.md) | 两组均通过 18/18 项测试，规划加拆单组的估算费用低约 20%。 | 每组仅测一个工程，费用差距主要来自输出 token 减少。 |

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
python -m unittest discover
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

可在任意目标项目目录直接调用 CLI，或将 [skills/synapse/SKILL.md](skills/synapse/SKILL.md) 接入 Codex / Antigravity / Claude Code：

```bash
# 查看模型、队列与调度状态
python /path/to/synapse/synapse.py status --brief --limit 3

# 提交审查任务（带源码上下文）
python /path/to/synapse/synapse.py submit "审查排队、取消和重试之间的竞态" \
  --kind review --file engine.py --wait 300

# 提交定点修复（AST 精准提取目标函数 + 逐字检查项）
python /path/to/synapse/synapse.py submit "修复空输入，返回空列表" \
  --parent 12 --kind fix --file parser.py --target-fn parse --check "def parse" --wait 300

# 运行可信测试验收，或手动写入审核依据
python /path/to/synapse/synapse.py verify 13 --timeout 120 -- python -m unittest
python /path/to/synapse/synapse.py approve 12 -e "已核对源码与复现结果"
```

---

## 适合谁用？

- **有本地显卡的开发者**：把边界清晰的编码、修复、审查、文档任务交给 16K–32K 本地模型，显著降低长输出截断与盲目重试频率。
- **重度使用高阶编程代理的用户**：让 Codex / Claude Code / Antigravity 当架构师与验收官，Synapse 负责把大量子任务派发给异构 Worker 池。
- **AI 工程与路由研究者**：开箱运行隔离可控的多架构消融实验（`direct` / `rules` / `jev_only` / `sync` / `async`），自带 8 维脱敏遥测。

---

## 详细说明与架构参考

### 系统架构

```mermaid
flowchart TD
    Host["宿主代理 / CLI (client.py) / Web 面板 (web/*)"] --> HTTP["本机同源 HTTP 服务 (synapse.py :8787)"]
    HTTP --> Eng["核心控制器 Engine (engine.py)"]
    Eng --> Prov["配置与 DPAPI / 环境变量密钥 (providers.py)"]
    Eng --> Plan["L0-L3 蓝图与缓冲 (planner.py)"]
    Eng --> Sched["CPU 侧决策器 Scheduler (scheduler.py)"]
    Eng --> Ctx["AST 上下文与窗口适配 (context_assembler.py)"]
    Eng --> Cache["分层 Prompt 与三层缓存 (cache_manager.py)"]
    Eng --> Mem["同项目本机记忆 (project_memory.py)"]
    Eng --> Solv["多策略 Solver / Loop Guard (solver.py)"]
    Eng --> Gates["L1-L5 门禁与恢复 (quality_gates.py)"]
    Eng --> Sec["安全网关 (security_gateway.py)"]
    Eng --> Tel["异步遥测与 8 维分析 (telemetry.py)"]
    Gates --> Iso["Git Worktree 隔离 (workspace_iso.py)"]
    Eng --> Mod["Chat / Jev 适配 (models.py)"]
    Eng --> DB[("SQLite WAL (.synapse/tasks.sqlite3)")]
    Tel --> DB
```

### 核心能力一览

| 核心模块 | 对应源码 | 解决什么问题 |
| :--- | :--- | :--- |
| **策略模式与异构 Worker 池** | `providers.py`, `engine.py`, `models.py` | 支持 `LOCAL_FIRST`（默认）/ `BALANCED` / `FAST` 三策略与 `single` / `pool` 并发池；每 Worker 独立并发数、超时、日 Token 预算、上下文上限与 3 错 60 秒熔断。 |
| **L0–L3 工程蓝图与 DAG 调度** | `planner.py`, `engine.py` | Kahn 拓扑校验与环检测、读写/写写文件冲突锁、前置依赖门控、滚动视野缓冲区与去重补料。 |
| **三层缓存与亲和队列** | `cache_manager.py` | ① 分层稳定 Prompt 前缀最大化 KV/Context Cache；② 精确 + 风险受控相似两级决策缓存；③ 已验收只读任务（`plan`/`review`/`docs`）7 天内容寻址结果缓存；④ 缓存亲和调度 + 防饥饿保护（最多跳过 3 次）。 |
| **AST 精准上下文与窗口适配** | `context_assembler.py` | 支持 `path:start-end` 行切片与 `--target-fn` Python AST 提取（保留导入、骨架与目标符号，SHA-256 缓存），调用前按 Worker 上下文窗口自动裁剪。 |
| **多策略 Solver 与循环保护** | `solver.py` | 9 种求解策略、11 类确定性错误分类、Progress Detector、Loop Guard、已验收经验沉淀，以及按指纹聚类的求助工单。 |
| **L1–L5 质量门禁与 Worktree 隔离** | `quality_gates.py`, `workspace_iso.py` | 独立 `.synapse/worktrees/task-<id>` 分支、写文件契约校验、受保护测试防篡改守卫（Protected Test Guard）、`--no-ff` 安全合并与中断任务恢复。 |
| **安全网关、遥测与离线研究模式** | `security_gateway.py`, `telemetry.py`, `alpha_research.py`, `perf_monitor.py`, `code_health.py` | SSRF / 密钥泄露 / Prompt 注入防线、三态分离的 8 维非阻塞遥测、SQLite 热备份，以及 100% 离线脱敏 ZIP 实验包与隔离 `Research Mode`。 |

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

# 导入 L0-L3 蓝图并查看滚动视野缓冲
python synapse.py plan import benchmarks/standard_suite.json
python synapse.py plan buffer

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
python compare.py --cache
python compare.py --ablation --quick
python pilot_level1.py --worker <LOCAL_ID>
python experiment_exp003_ablation.py --worker <LOCAL_ID> --judge <JUDGE_ID>
# EXP-004 离线检查题库和缓存失效逻辑，不调用模型
python exp004_runner.py --gate0
# 云端对照实验会产生实际 API 调用；请先复制 benchmarks/pricing.example.json 填写实际单价
python experiment_exp003_deepseek.py --provider <CONTROL_ID> --pricing my-pricing.json
```

</details>

<details>
<summary><strong>完整项目结构</strong></summary>

```text
synapse/
├── synapse.py                    # 本机 HTTP 服务、单实例锁与 CLI 主入口
├── client.py                     # 纯 stdlib JSON CLI 客户端与脱敏校验
├── engine.py                     # 持久化任务队列、DAG 门控、Pool 派发与模块编排
├── providers.py                  # 模型端点配置、DPAPI/环境变量密钥、限额与策略模式
├── scheduler.py                  # CPU 侧异步/同步/规则决策分类与熔断器
├── models.py                     # OpenAI Chat Completions & Jev 适配器与平滑路由
├── context_assembler.py          # 行范围切片、Python AST 提取与动态窗口适配
├── cache_manager.py              # 分层 Prompt 排序、三层缓存与亲和调度
├── project_memory.py             # 同项目已验收历史记忆召回（仅本机回环按需开启）
├── planner.py                    # L0-L3 蓝图校验、原子导入与滚动缓冲补料
├── solver.py                     # 9 策略求解器、11 类错误分类、Loop Guard 与求助聚类
├── quality_gates.py              # L1-L5 质量门禁、受保护测试守卫与中断恢复
├── workspace_iso.py              # Git Worktree 隔离、写契约校验与安全合并
├── security_gateway.py           # 安全边界、SSRF/密钥/注入检测
├── telemetry.py                  # 异步批量遥测采集与 8 维聚合分析
├── perf_monitor.py               # HTTP 与任务阶段 APM 性能监控
├── code_health.py                # 静态代码健康扫描
├── backup_manager.py             # SQLite 热备份与恢复管理
├── alpha_research.py             # 隐私优先脱敏 ZIP 实验包与离线 Research Mode
├── lab.py / compare.py           # 内置能力评估题库与多模式隔离基准对比
├── experiment_config.py          # 实验端点选择与临时运行配置
├── pilot_level1.py               # Level 1 自主开发试点脚本
├── experiment_exp003_*.py        # EXP-003 消融与同模型对照实验脚本
├── exp004_runner.py              # EXP-004 题库校验、云端与本机对照实验
├── web/                          # 零构建浏览器控制台（HTML/CSS/Vanilla JS）
├── benchmarks/                   # 标准化 12 任务基准集与计价模板
├── docs/                         # 架构手册、指标规范、消融报告与测试指南
├── skills/synapse/SKILL.md       # 宿主编程代理（Codex / AGY）协同技能说明
└── tests/                        # 全模块单元、可移植性与 V2 集成测试套件
```

</details>

---

## 文档与实验报告索引

- **架构与规范**：[V2.1 架构参考手册](docs/V2_ARCHITECTURE.md) · [遥测数据与指标规范](docs/METRICS_SPEC.md) · [研究审计](docs/RESEARCH_AUDIT.md)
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
