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

## 实测结果总览（单机可复现对照实验）

以下数据全部来自本仓库可复现实验脚本的单机实测（无外推或虚构指标）；在推广到其他模型或工程规模前，请务必一并查看表后的**实验范围与局限**。

| 实测场景 | 直接做 / 基准组 | 接入 Synapse 完整架构 | 实测变化与适用边界 |
| :--- | :--- | :--- | :--- |
| **本地 16K 小模型 · 2×2×2 全因子消融**<br>（[`EXP-003`](docs/EXP_003_ABLATION_REPORT.md)，32 轮，每组 `n=2`，14 项受保护 L5 单测） | **冷态**：`50%` 全通（`13.0/14`），`240.78 ± 95.03s`<br>**热态**：`50%`（`13.0/14`），`243.21 ± 98.15s`<br>KV `0.0%` · 分类 `1/2 (50%)` | **冷态**：**`100%`（`14.0/14`）**，`244.03 ± 4.99s`<br>**热态**：**`100%`（`14.0/14`）**，**`174.32 ± 0.10s`**<br>跨任务前缀 **`72.0%`** / 热态 Radix KV **`89.4%`** · 分类 **`4/4 (100%)`** | **全通率 +50 pp**（截断 `0/48` vs `26/29`）；热态 **-28.3%**（大头来自未改动代码 `T4` 命中只读结果缓存省 ~49s）；`±0.10s` 为 `n=2`、`temp=0` 确定性回放抖动 |
| **10 题全隐式语义路由对照**<br>（[`EXP-002`](docs/EXP_001_002_REPORT.md)，10 道无关键词任务） | `2/10 (20%)` 纯 Python 规则<br>总耗时 `201.24s` · 通过 `10/10` | **`9/10 (90%)`** `async` / **`10/10 (100%)`** `sync`<br>`async` 总耗时 `214.66s` · 通过 `10/10` | **分类准确率 +70 pp**；`async` 将 `38.02s` CPU 分类掩盖至 **`0.61s`**（`wall - gen`），但 5 题升档 `medium` 使生成增加 `+13.51s`（天花板效应：两组均 `10/10`） |
| **同云端模型成本对照**<br>（[`EXP-003-DS`](docs/EXP_003_DEEPSEEK_REPORT.md)，5 模块 18 项受保护单测，`deepseek-flash`） | `18/18` 通过（2 轮，首轮撞 `16384` 上限）<br>缓存 `53.75%` · 输出 `21,747` tok<br>总计 `$0.027145` | **`18/18` 通过**（5/5 一次首通，0 重试）<br>缓存 **`81.37%`** · 输出 **`17,320`** tok<br>总计 **`$0.021682`**（Planner `$0.001843` + 5 Worker `$0.019839`） | **总费用 -20.13%（含规划层）**、**思考链 -26.1%**；敏感性核验：按保守 40:1 缓存价差仍省 **19.34%**，零缓存折扣仍省 **10.92%** |
| **部署与运行开销** | Docker / Node / Redis / 重型 SDK | **纯 Python 3.10+ 标准库 + SQLite WAL + Git** | **零 `pip install`**、仅本机回环面板（`127.0.0.1:8787`）、**252 项自动化测试** |

**核心范围与局限（读数据时请注意）**：
- **KV 缓存真实口径**：100% 读取后端真实返回的 `usage.prompt_tokens_details.cached_tokens / prompt_tokens`（非本地字符串估算）。不同新任务之间的真实前缀共享率为 **`72.0%`**（`11,296 / 15,681` tok 共享 `2,824` tok 前缀）；热态 `89.4%–100.0%` 来自多前缀 Radix KV 池在原样重跑时保留了历史完整 Prompt。
- **只读结果缓存适用条件**：H 组热态再降 ~49 秒主要来自 `T4` 命中只读结果缓存（`0ms`）；代码文件改动会自动触发失效，因此该收益适用于未改动模块的重复审查/规划/文档查询，不适用于改代码后的首次重审。
- **`0.61s` 异步开销 vs 消融冷态耗时**：`EXP-002` 的 `0.61s`（`wall - gen`）是在生产 `Engine` 异步预判队列下测得；`EXP-003` 为严格控制变量采用逐题同步调用 Jev（最干净的 `H vs E` 对照对冷态差为 `+18.26s`，其中 `+13.44s` 是同步等待）。
- **早期 `EXP-001` 说明**：`EXP-001` 的 `5.07x` 产出倍率产生于云端 `max_tokens=4096` 受限前提（对照组 8/13 次撞截断），不代表通用倍率；公平云端成本对照请以 `EXP-003-DS`（`16384` 上限、两组均 18/18 满通）为准。

<details>
<summary><strong>历史实验所用模型规格与硬件环境</strong></summary>

*Synapse 本身不绑定任何特定模型或远端地址，新安装默认留空。*

- **本机执行模型（`neutrino-2`）**：Fermion Research 发布的 26.4B 循环架构推理模型（基于 Thinking Machines Lab 的 *Inkling-2-Mini*，压缩至 4.80 GB <2-bit 权重 + **Fermion-KV** 4-bit 多前缀 Radix KV Cache），运行于 Windows 11 · RTX 4060 Laptop GPU (8 GB VRAM) · 32 逻辑核 CPU · 31.8 GB RAM，`16K` 上下文、`max_tokens=4096`。
- **本机决策模型（`JevK5-4B`）**：`jevk5-4b-v0.3-q5_k_m`（基于 **`Qwen3.5-4B`** 微调的 Apache-2.0 开源 System One 决策模型，`Q5_K_M` 量化，CPU 运行 `/v1/systemone`，单次前向直出校准概率分布、零生成 Token）。
- **云端对照模型（`deepseek-flash`）**：DeepSeek 官方 API 文档（`api-docs.deepseek.com`）中 **`DeepSeek-V4.1-Flash`**（`DeepSeek-V4.1-Flash-1214`，`https://api.deepseek.com/v1`）的正式模型 ID；计价按 2026-12-29 官方口径（高峰期缓存命中 `$0.006/1M`、未命中 `$0.30/1M`、输出 `$1.20/1M`，低谷期 5 折）。

</details>

**实测观测到的核心机制**：
1. **原子拆分（`split`）显著改善有限输出窗口下的完成率**：在 `EXP-003` 中将 3 模块拆成单模块小契约后，16K 本地模型的 4096 输出截断从 `26/29` 降至 `0/48`；在 `EXP-003-DS` 中使云端推理思考链减少 `26.1%`。
2. **分层前缀 + 缓存（`split × cache`）压低重复预填充与输出漂移**：子任务字节级共享不可变 `system` 前缀，实现跨任务前缀缓存复用（本机 `72.0%`、云端 `81.37%`）并消除随机盐带来的输出波动。
3. **规划与执行分离（`LOCAL_FIRST`）聚焦高阶额度**：让 Codex / Claude Code / Antigravity 等宿主代理专注蓝图规划、测试验收与聚类求助，把边界清晰的子任务卸载给本机或低成本 Worker。

---

> [!NOTE]
> ### 坦诚声明：这是我 Vibe Coding 的产物
>
> **不藏着掖着——Synapse 是我用 Vibe Coding（AI 辅助工程）一步步磨出来的产物。** 最初只是为了解决自己的真实痛点：怎么在消费级本地显卡上稳定跑小模型写代码、顺便把云端编程代理的额度省下来。
>
> 你可以放心试用的部分，以及目前还粗糙的地方：
> - **靠谱的地方**：零第三方依赖、纯本机回环服务（绝不偷偷联网上报）、**252 项单元与集成测试**已接入 Linux + Windows 双平台 CI，实验脚本和遥测口径全部公开可复现（缺失指标一律标 `null`，绝不造假）。
> - **粗糙的地方**：部分核心文件偏长、代码结构带有快速迭代的痕迹、文档与界面目前仍以中文为主。
> - **为什么现在就开源**：实测出来的「16K 本地模型 100% 全通」「同模型云端省费 20.13%」这两个结果让我觉得它已经对别人也有价值。非常欢迎大家提 Issue、拍砖、重构或跑一份你显卡上的基准数据——详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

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
- **实证实验报告**：[EXP-001/002 报告](docs/EXP_001_002_REPORT.md) · [EXP-003 2×2×2 全因子消融](docs/EXP_003_ABLATION_REPORT.md) · [EXP-003 异常与改进清单](docs/EXP_003_ANOMALIES_AND_IMPROVEMENTS.md) · [EXP-003 同模型成本对照](docs/EXP_003_DEEPSEEK_REPORT.md)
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
