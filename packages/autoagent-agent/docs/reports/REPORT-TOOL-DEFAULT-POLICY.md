# Tool Default Policy 实施报告

提交 `b0c5b71`，分支 `agent-rebuild`，待复审。

## 实现与回归

- `Tool`、`FunctionTool`、`MCPTool` 声明可修改的 `default_policy`。普通策略全部弃权时，优先使用调用方显式默认策略，其次读取工具默认策略。默认策略必须给出决定。无权限配置仍跳过解析与 Resolver。
- F1 在求值处使用 `getattr` 兼容未声明新属性的旧工具，仓内协议实现同步更新。F8 支持 `parsed_args`（含空字典），直接传给 Resolver 与 Policy，省略时沿用一次解析与异常传播语义。
- F2 批量加载入口物化策略迭代器，各 MCP 工具独立持有列表。`test_mcp_tools.py` 覆盖生成器、分页、独立修改和直接构造。`test_tools_policy.py` 覆盖新旧工具、动态替换与清空、同步与异步兜底、优先级及参数透传。
- 无新增依赖，未更改 Core 和其他工具集的契约。Workflow 的审批恢复与调用错误分类留待 Phase 8。

## 验证

本地锁定环境运行 Agent 基础包及独立包测试，各 91 通过、43 跳过。启用 mcp 与 skills 的全仓测试 997 通过、1 跳过。全仓 Ruff lint 通过，Agent src 与 tests 格式检查 50 个文件通过。

[三平台 CI 51408097743](https://github.com/lilislight/autoagent-next/actions/runs/51408097743) 已完成，Python 3.12 的 [Linux](https://github.com/lilislight/autoagent-next/actions/runs/51408097743/job/158844727839)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/51408097743/job/158844727679)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/51408097743/job/158844727323) 均通过。
