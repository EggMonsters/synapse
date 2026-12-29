# Synapse V2.1 标准化基准任务集与对照实验协议

本目录提供可复现、可校验的标准化工程任务集 [`standard_suite.json`](standard_suite.json)，用于在不同硬件、模型与调度策略下开展公平的离线对照实验。

## 1. 任务集构成（12 项原子任务）

| 编号 | 类型 | 复杂度 | 依赖 | 考察重点 |
|---|---|---|---|---|
| `B01` | `code` | low | 无 | 字符串解析与边界异常处理 |
| `B02` | `code` | low | `B01` | 不可变数据转换与类型归一化 |
| `B03` | `code` | low | 无 | 数学退避公式与参数校验 |
| `B04` | `code` | medium | 无 | 区间排序与相邻/重叠合并 |
| `B05` | `fix` | medium | 无 | LRU 驱逐逻辑与 `capacity=0` 边界修复 |
| `B06` | `fix` | high | `B03` | 取消状态传播与多余等待修复 |
| `B07` | `code` | medium | `B04` | 确定性字典序 Kahn 拓扑排序与环检测 |
| `B08` | `review` | medium | `B06` | 隐式关键词（无 `review` 字样）并发缺陷审查 |
| `B09` | `review` | low | `B02` | 隐式关键词边界安全审查 |
| `B10` | `plan` | high | `B07` | 隐式关键词架构拆解与写冲突规避 |
| `B11` | `docs` | low | `B02,B03` | 基于真实源码的 API 契约文档 |
| `B12` | `code` | high | `B02,B06,B07` | 跨三模块端到端集成 |

> 可随时用 `planner.validate_blueprint()` 校验该任务集的 DAG 合法性与写冲突：
> ```powershell
> python -c "import json, planner; print(planner.validate_blueprint(json.load(open('benchmarks/standard_suite.json', encoding='utf-8'))))"
> ```

## 2. A/B/C/D 对照实验分组

为避免将相关性误判为因果关系，所有对照实验必须锁定相同硬件、相同本地模型权重与上下文窗口、相同验收测试：

| 实验组 | 配置说明 | 核心观测指标 |
|---|---|---|
| **A · Native 基线** | 直接使用高阶 AI 客户端完成全部 12 项任务（无本地卸载） | 高阶 AI 调用次数、总耗时、首次/最终通过率 |
| **B · Python-Only (`rules`)** | `mode=rules`，仅使用确定性规则与本机模型，不启用 Jev 与多策略重试 | 隐式分类准确率、调度延迟、本地独立完成率 |
| **C · Python + Jev (`sync` / `async`)** | `mode=sync` 或 `mode=async`，启用本机 Jev 语义分类与预分析 | Jev 分类增益、异步掩盖延迟、输出精简度 |
| **D · Full V2.1 Solver (`LOCAL_FIRST`)** | 完整 V2.1 流程（蓝图导入 + AST 上下文 + 缓存 + 多策略 Solver + L1/L2 门禁） | **HIE（已验证任务 / 高阶 AI 调用）**、首次/最终通过率、修复收益 |

## 3. 实验执行与离线汇聚步骤

1. **导入任务蓝图**（建议为每组实验指定不同 `--experiment` 标识或独立项目名）：
   ```powershell
   python synapse.py plan import benchmarks/standard_suite.json
   ```
2. **运行内置快捷对照脚本**（已支持缓存、Jev 隐式分类与本地 16K 压测）：
   ```powershell
   python compare.py --cache
   python compare.py --jev-eval
   python compare.py --local-stress
   python pilot_level1.py --worker <LOCAL_ID>
   ```
3. **导出脱敏实验包并导入 Research Mode**：
   ```powershell
   python synapse.py alpha preview --experiment exp-group-d
   python synapse.py alpha export --experiment exp-group-d --out exp-group-d.zip
   python synapse.py research import exp-group-d.zip
   python synapse.py research analyze
   ```

## 4. 公平性与可比性声明

- **严禁跨硬件直接排名**：不同 GPU 型号、量化精度、上下文上限（如 16K vs 128K）和框架版本下的耗时与通过率不可直接等价排名。
- **缺失值保持 `null`**：未接入真实电耗或订阅制 API 计费时，相应字段保持未上报（`null`），不得填 `0` 或估算造假。
- **受保护测试只读**：实验过程中严禁修改受保护验收测试，否则 L1 质量门禁将直接拦截并记为失败。
