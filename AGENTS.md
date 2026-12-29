1. 请先阅读 `skills/synapse/SKILL.md`，按照规范使用 Synapse 协同流程。
2. 开始工作前运行 `python synapse.py status --brief --limit 3`，检查当前状态与任务配置。
3. 需要启动本地协同服务时，运行 `python synapse.py serve`。
4. 仅应用经过审查确认的改动，确保变更清晰且范围可控。
5. 提交审批前必须运行测试，验证所有相关用例通过。
6. 确认改动与测试结果无误后再提交审批，不交付未验证的变更。
