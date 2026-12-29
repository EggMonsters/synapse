# Synapse V2.1 Alpha 外部测试与离线数据共享指南

> **核心承诺**：Synapse Alpha 测试采用 **100% 离线数据采集与手动分享架构**——不部署任何中央服务器、不联网自动上传、不注册账号、不读取硬件序列号或 MAC 地址、默认不导出源码/密钥/提示词/本地路径。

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
2. **运行测试任务**：
   - 推荐直接运行内置标准实验或真实小项目：
     - 标准化基准任务集：[`benchmarks/standard_suite.json`](../benchmarks/standard_suite.json)（参见 [`benchmarks/README.md`](../benchmarks/README.md)）
     - Level 1 自主开发试点：`python pilot_level1.py --worker <LOCAL_ID>`
     - Jev 隐式语义评测：`python compare.py --jev-eval`
     - 缓存加速对照：`python compare.py --cache`
3. **查看本地遥测统计**：
   - 在 **「数据分析」** 页面可实时查看 8 大统计维度（模型能力、任务粒度、缓存分层、Jev 调度、Solver 策略、规划缓冲、高端 AI 求助与只读优化建议）。

---

## 3. 脱敏预览、离线导出与手动分享

### 3.1 通过控制台 UI（推荐）
1. 进入 **「Alpha 与研究」→「Alpha 实验包导出（测试者端）」**。
2. 勾选需要包含的数据类别（`summary`、`tasks`、`attempts`、`telemetry`、`experiments`、`escalations`）与导出范围（全部 / 最近 N 天 / 指定项目 / 指定实验 / **仅自上次导出以来的增量**）。
3. 点击 **「预览脱敏数据」**，先检查记录数、预计体积和前 3 行脱敏样例。
4. 确认无敏感信息后，点击 **「下载脱敏 ZIP 实验包」**，将生成 `synapse-alpha-<id>-<timestamp>.zip`。
5. 通过可信渠道手动将该 ZIP 文件发送给研究者。

### 3.2 通过命令行 CLI
```powershell
# 查看当前匿名 ID、硬件摘要、上传地址与采集开关
python synapse.py alpha settings

# 预览增量脱敏数据
python synapse.py alpha preview --incremental

# 方式一（离线）：导出脱敏 ZIP 实验包并自行选择分享方式
python synapse.py alpha export --incremental --out my-alpha-batch.zip

# 方式二（可选 HTTPS 手动上传）：仅当你连接可信研究方提供的上传地址时使用，默认留空且上传需 --confirm
python synapse.py alpha upload --confirm --incremental --upload-url https://example.com/api/v1/upload --token <邀请码>

# 关闭本机遥测采集
python synapse.py alpha settings --disable

# 清空本机已采集的遥测数据（不删除任务历史）
python synapse.py alpha clear
```

---

## 4. 隐私保护与脱敏说明（严守底线）

每个 ZIP 实验包仅包含 4 个受 SHA-256 校验和保护的文件：`manifest.json`、`summary.json`、`records.json`、`records.csv`。

| 维度 | 导出内容 | 明确排除（绝不导出） |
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
