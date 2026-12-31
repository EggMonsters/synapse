---
name: synapse
description: 当用户指定 Synapse 或要求使用这套本机优先的自适应 AI 工程任务控制器进行规划、开发、修复、审查或验收时使用。通过任务队列将可独立执行的子任务优先委派给已配置的本地模型或异构 Worker 池，由宿主负责规划、整合、验证和交付。
---

# Synapse

在目标项目目录调用 `python <path-to-synapse>/synapse.py`。下文用 `synapse.py` 表示此脚本路径。面板位于 http://127.0.0.1:8787/ ，接口和 CLI 共用任务编号。

1. 用 `python synapse.py status --brief --limit 3` 查看模型、队列与调度状态。若服务未运行，后台启动 `python synapse.py serve`。新安装未预设生成端点，先在面板「模型与 API」获取模型或填写模型 ID，保存并设为主生成。面板「模型与 API」可独立配置执行与决策接口（`/v1` Chat Completions，Bearer 可选，自定义接口默认不发 `reasoning_effort`、关闭时用服务端默认；或 Jev `/v1/systemone`；API Key 支持 Windows DPAPI 或绑定到指定 Base URL 的 SYNAPSE_KEY_* 环境变量）。切换仅影响新任务，远端端点会接收任务数据。
2. 宿主负责理解需求、拆分、整合和交付。复杂任务可先用 `--kind plan` 获取计划，审核后按依赖拆成小任务。按需传入源文件或上游任务编号，只带必要上下文。默认项目名为当前目录名；具名项目（非「默认项目」）可命中已验收分类缓存，并在使用已启用项目记忆的本机回环模型时自动附带同项目已验收历史摘要作为不可信背景参考。
3. 阅读返回的 output、error 与 status。对照仓库核实模型建议，编辑目标文件并运行可信测试。把模型输出视为待审的代码或资料。测试命令来自项目或宿主，模型生成的命令需要独立核实。
4. 任务进入 review 后，默认由宿主代理（Codex / AGY）用 `verify` 执行测试或用 `approve` / `reject` 写入审核依据完成验收，用户也可在面板手动接管。失败时记录具体原因，按需重试并查看新编号，向用户报告实际交付物、测试结果和遗留问题。

## 命令示例

在项目目录中运行，示例编号应替换为真实返回值。

```powershell
python synapse.py submit "分析解析器的空输入处理" --kind review --file parser.py --wait 300
python synapse.py submit "修复空输入，返回空列表" --parent 12 --kind fix --file parser.py --check "def parse" --wait 300
python synapse.py show 13
python synapse.py verify 13 --timeout 120 -- python -m unittest
python synapse.py approve 12 -e "已核对源码和空输入复现结果"
python synapse.py reject 14 -e "缺少针对空输入的回归测试"
python synapse.py retry 14 --wait 300
```

可选类型为 auto、plan、code、fix、review、docs。默认自动选择推理强度，可用 `--effort low` 等覆盖。支持 `single` 与 `pool`（异构多 Worker 并行，每端点独立并发/超时/日预算/故障隔离，不绑定厂商）模式；新安装默认按 Python 规则分类，配置决策端点后可选 `async` 模式（预分析后续 4 个排队任务，超时 5 秒，连续失败 3 次熔断 60 秒，不可用或迟到时回退 Python 规则），另支持 `sync`、以及三种对照模式：`direct`（无中间层直连生成模型）、`rules`（仅 Python 中间层，跳过 Jev）、`jev_only`（仅 Jev 独立决策，跳过 Python 规则/缓存/记忆），并可通过 `submit --mode ...` 单任务覆盖或运行 `python -m experiments.benchmarks.compare --ablation [--quick]` 做四架构消融实测。用 `--file` / `--read-file`（支持 `path:start-end` 行范围）配合 `--target-fn` 做 AST 精准提取（SHA-256 防重解析，总计最多 36000 字符；CLI 默认不回显大体积 `context` 以省宿主 Token，`show ID --full` 查看原文），支持 `--write-file`（并发写冲突隔离）、`--depends-on`（DAG 前置依赖）、`--test-cmd`、`--worker`、`--priority`（-5 至 10）、`--no-cache`（跳过只读结果缓存）、`--check`，以及 `worktree create|test|merge|clean`（Git Worktree 隔离测试与安全合并）、`plan import|buffer|list|replenish`（L0–L3 规划蓝图与滚动补料）、`solve|pause|resume`（Solver 多策略求解）、`escalations list|resolve`（高端 AI 求助队列）、`analytics [--export csv|json]`（8 域遥测分析）、`adr list|add`、`recover`、`invalidate`、`alpha settings|preview|export|clear`（离线脱敏实验包）、`research import|packages|analyze|delete`（独立 `.synapse/research.sqlite3` 离线研究模式）、`wait ID`、`lab all`、`python -m experiments.benchmarks.compare --cache|--jev-eval|--local-stress`、`python -m experiments.benchmarks.pilot_level1 --worker <LOCAL_ID>`。
