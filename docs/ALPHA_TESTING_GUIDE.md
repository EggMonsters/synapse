# Synapse V2.1 Alpha 测试与离线数据分享指南

**Alpha 在本机预览、导出和导入实验数据。** 参与测试无需分享数据。如果愿意分享，请先检查脱敏内容，再自行将 ZIP 文件交给研究者。

使用云端模型时，任务内容会发往所选模型服务。处理敏感项目时，请先确认模型和项目的外发设置。

---

## 1. 环境准备与安装（测试者端）

1. **系统要求**：
   - Python **3.10+**（推荐 3.12，零第三方强制依赖，仅用 Python 标准库 + 内置 SQLite3）
   - Git（用于并行任务 Worktree 隔离）
   - 本地推理服务（如 Neutrino-2 / llama.cpp / Ollama / vLLM 的 OpenAI 兼容 `/v1` 端点），可选本机 Jev 决策端点或自备云端 OpenAI 兼容 API
2. **获取并验证工程**：
   ```powershell
   cd <path-to-synapse>
   python -m unittest discover -v
   ```
3. **启动本地控制台**：
   ```powershell
   python -X utf8 synapse.py serve --open
   ```
   浏览器将打开 `http://127.0.0.1:8787/`（仅监听本机回环地址 `127.0.0.1`）。
4. **配置模型与运行模式**：
   - 在 **「模型与 API」** 添加端点、获取或手填模型 ID，保存并设为主生成。新安装默认使用 Python 规则；如需同时启用云端模型（如 DeepSeek），可在端点卡片点击 **「加入并行启用」**。
   - 默认运行策略为 **`LOCAL_FIRST`（本地优先、极限节省高端 AI 算力）**；可将敏感项目加入 `local_only_projects` 禁止外发至任何云端 API。

---

## 2. Alpha 标准化测试流程

1. **检查匿名设置**：
   - 进入控制台左侧 **「Alpha 与研究」→「Alpha 实验包导出（测试者端）」**（或运行 `python synapse.py alpha settings`）。
   - 系统会自动生成一个随机匿名 `install_id`（32 位十六进制随机数，与硬件序列号无关）。
   - 可选填一个非实名别名（例如 `tester-a`），切勿填写真实姓名、邮箱或手机号。
2. **运行测试任务**
   - 首次测试建议在当前控制台提交并完成一个不含敏感信息的小任务，再按第 3 节查看记录。也可参考以下基准与试点。部分脚本使用独立的临时数据库，生成的本地报告不一定包含在当前控制台的实验包中。
     - 标准化基准任务集：[`benchmarks/standard_suite.json`](../benchmarks/standard_suite.json)（参见 [`benchmarks/README.md`](../benchmarks/README.md)）
     - Level 1 自主开发试点：`python pilot_level1.py --worker <LOCAL_ID>`
     - Jev 隐式语义评测（跳过已保存端点的额外连通性测试）`python compare.py --jev-eval --no-provider-check`
     - 缓存加速对照：`python compare.py --cache`
3. **查看本地遥测统计**：
   - 在 **「数据分析」** 页面可实时查看 8 大统计维度（模型能力、任务粒度、缓存分层、Jev 调度、Solver 策略、规划缓冲、高端 AI 求助与只读优化建议）。

---

## 3. 预览数据并导出离线实验包

### 3.1 在控制台预览

1. 进入 **「Alpha 与研究」→「Alpha 实验包导出（测试者端）」**。
2. 在 **「离线导出实验包」** 中选择要分享的数据类别和范围。第一次建议选「指定项目」或「最近 N 天」，只分享需要的部分。
3. 点击 **「预览脱敏数据」**，核对各类记录数、预计体积和最多 3 条样例。调整类别或范围后请重新预览。

| 类别 | 可用于分析的内容 |
|---|---|
| `summary` | 汇总统计，单独计数 |
| `tasks`、`attempts` | 任务类型、状态、尝试次数、耗时及错误类别 |
| `telemetry` | 模型运行、Token 用量和缓存指标 |
| `experiments`、`escalations` | 实验记录和升级求助情况 |

### 3.2 下载 ZIP

点击 **「下载脱敏 ZIP 实验包」**，检查包内文件后，自行决定是否通过可信渠道交给研究者。研究者按第 5 节将 ZIP 导入本机研究库。

> 选择「仅自上次导出以来的新增」时，导出会更新上次导出时间。请保留下载的 ZIP。若需再次导出同一批记录，请按原项目或日期范围重新预览。

### 3.3 命令行操作（可选）

以下示例使用最近 7 天的记录。先检查本机设置与预览结果。

```powershell
python synapse.py alpha settings
python synapse.py alpha preview --days 7
```

离线保存时执行以下命令。

```powershell
python synapse.py alpha export --days 7 --out my-alpha-batch.zip
```

### 3.4 排查空记录

- **预览显示 0 条**。先核对类别和范围。仅选择汇总时，明细数可以为 0。运行 `python synapse.py alpha preview` 查看未筛选的结果，并确认控制台使用的是运行任务时的数据库。
- **研究库为空**。下载 ZIP 不会自动将其导入 Research Mode。请在研究者端导入实验包，再运行 `python synapse.py research packages` 查看已导入的包。
- **导入后没有新增记录**。查看导入结果里的 `duplicate_package` 和 `skipped_duplicates`，确认实验包或记录是否已经导入。

### 3.5 管理本机数据

- `python synapse.py alpha settings --disable` 将本机采集开关设为关闭。已有任务和历史记录仍可能出现在预览中。
- `python synapse.py alpha clear` 会清除本机遥测记录并重置增量导出时间。它会保留任务历史，也不会撤回已经分享的实验包。排查记录缺失时请勿执行清除操作。

---

## 4. 隐私保护与脱敏范围

ZIP 中的 `manifest.json` 记录包 ID、安装 ID、导出范围和其余三个文件的 SHA-256 校验值。汇总见 `summary.json`，明细见 `records.json` 和 `records.csv`。同一安装 ID 可关联多次提交。分享前请检查包内文件，尤其是别名和自定义标签。

| 维度 | 导出内容 | 脱敏或排除对象 |
|---|---|---|
| **身份标识** | 随机生成的匿名 `install_id`、可选匿名 `tester_alias` | 操作系统用户名、主机名、主板/CPU/GPU 序列号、MAC 地址、IP 地址 |
| **硬件规格** | 操作系统大类、CPU 逻辑核数、内存总量(GB)、GPU 型号与显存(GB) | 任何唯一设备 UUID/Serial |
| **工程与任务** | 项目名单向 SHA-256 哈希（`proj_<12hex>`）、任务类型/复杂度/状态、耗时、Token、缓存命中数、策略、错误大类、测试通过数 | **项目源码、原始 Prompt、模型完整输出、上下文全文、任务标题原文、原始报错栈、读写文件路径** |
| **密钥与路径** | 递归正则清洗后的 `[PATH]` / `[USER]` / `[REDACTED]` 占位符 | API Key（`sk-*`/`AIza*`/`ghp_*`/Bearer/JWT/Private Key）、Windows/POSIX 本地绝对路径、邮箱 |

---

## 5. 研究者端：Research Mode 离线合并与横向分析

研究者无需搭建服务器，直接在本地 Synapse 控制台完成多位测试者数据的汇总分析：

1. **隔离数据库**：所有导入的实验包均写入独立数据库 `.synapse/research.sqlite3`，绝不污染研究者自身的任务库 `.synapse/tasks.sqlite3`。
2. **安全导入与防重复**：
   - 在 **「Alpha 与研究」→「Research Mode（研究者端离线合并分析）」** 拖拽或批量选择多个 `.zip` 文件（或运行 `python synapse.py research import a.zip b.zip`）。
   - 系统自动执行：**Zip-Slip 路径穿越拦截 → Zip-Bomb 体积/条目限制 → `schema_version` 校验 → SHA-256 逐文件校验和验证 → 二次强制 PII/路径脱敏 → 按 `package_id` 与 `(install_id, record_type, original_id, ts)` 双重去重**。
3. **多维筛选与对比**：
   - 支持按测试者（`install_id`）、GPU、模型、框架版本、任务类型、调度模式（`rules` / `sync` / `async` / `adaptive`）和实验名筛选。
   - 若当前筛选结果跨越多种 GPU 或多个框架版本，界面将自动展示 **「跨环境对比警告」**，防止产生不公平的模型排名。
4. **定向删除**：
   - 支持按单个实验包（`package_id`）、按测试者（`install_id`）或按实验（`experiment`）随时彻底删除研究库中的对应数据。
   ```powershell
   python synapse.py research packages
   python synapse.py research analyze --scheduling-mode async
   python synapse.py research delete --install-id <install_id>
   ```
