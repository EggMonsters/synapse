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

## 核心结论先行（30 秒看完值不值得试）

不讲虚的，直接看 **Synapse V2.1** 在可复现对照实验里的真实数据：

| 实测场景 | 直接做 / 基准组 | 接入 Synapse 完整架构 | 核心收益 |
| :--- | :--- | :--- | :--- |
| **本地 16K 小模型 · 2×2×2 全因子消融**<br>（[`EXP-003`](docs/EXP_003_ABLATION_REPORT.md)，32 轮冷热实测，14 项受保护 L5 单测） | `50%` 全通（`13.0/14`）<br>耗时 `243.21 ± 98.15s`<br>KV 命中 `0.0%` | **`100%` 全通（`14.0/14`）**<br>耗时 **`174.32 ± 0.10s`**<br>热 KV **`89.4%`** · 隐式分类 **`100%`** | **全通率 +50 pp**、**提速 28.3%**、耗时抖动从 **`±98.15s` 收敛至 `±0.10s`** |
| **同云端模型成本对照**<br>（[`EXP-003-DS`](docs/EXP_003_DEEPSEEK_REPORT.md)，5 模块 18 项受保护单测，`deepseek-flash`） | `18/18` 通过（撞截断跑 2 轮）<br>前缀缓存 `53.75%` · 输出 `21,747` tok | **`18/18` 通过**（5/5 一次首通，0 重试）<br>前缀缓存 **`81.37%`** · 输出 **`17,320`** tok | **实际 API 费用直省 20.13%**、**思考链减少 26.1%**、缓存命中 **+27.6 pp** |
| **部署与运行开销** | Docker / Node / Redis / 重型 SDK | **纯 Python 3.10+ 标准库 + SQLite WAL + Git** | **零 `pip install`**、仅本机回环面板（`127.0.0.1:8787`）、**252 项自动化测试** |

**为什么有效（3 句话原理）**：
1. **原子拆分（`split`）决定正确率**：把巨型需求拆成单模块小契约，彻底消除 16K 本地模型撞输出截断的问题，也大幅压低云端推理模型的思考链膨胀。
2. **分层前缀 + 缓存（`split × cache`）决定速度与成本**：多个子任务字节级共享不可变 `system` 前缀，让重复上下文在本地 KV Cache / 云端 Context Cache 里近乎免费复用。
3. **规划与执行分离（`LOCAL_FIRST`）省高阶额度**：让 Codex / Claude Code / Antigravity 等高阶代理专注蓝图拆分、验收把关与聚类求助，不再把昂贵额度烧在反复修边角和搬运上下文上。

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

- **有本地显卡的开发者**：把边界清晰的编码、修复、审查、文档任务交给 16K–32K 本地模型，不再被截断和死循环折磨。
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
