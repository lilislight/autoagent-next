# Tool `default_policy` 归属调整与求值边界 — 最终验收

- 日期：2026-12-24；负责人确认正式验收。
- 分支：`agent-rebuild`；最终生产/测试提交 `b0c5b71`。
- 依据：[TOOL-DEFAULT-POLICY.md](../requirements/TOOL-DEFAULT-POLICY.md)、[实施报告](../reports/REPORT-TOOL-DEFAULT-POLICY.md)、DESIGN §6.2–6.3/§6.8/§9、AD-022。
- **结论：Phase 3.3 / 5 增量需求已验收。**

## 1. 源码与契约核对

- `Tool` Protocol、`FunctionTool` 与 `MCPTool` 均新增公开可变属性 `default_policy: ToolPolicy | None = None`，工具默认兜底权限直接归属具体工具实例，`ToolSet` 保持纯集合不变。
- **F1（旧自定义 Tool 兼容）**：`evaluate_tool_policy` 通过 `getattr(tool, "default_policy", None)` 安全读取工具默认策略；仓内 `_CustomProtocolTool`、`_CustomTool` 同步补齐属性，并增加删除 `default_policy` 属性的向后兼容回归。
- **F2（MCP 批量加载生成器安全）**：`load_mcp_tools` 在分页循环入口通过 `tuple(policies)` 一次性物化策略迭代器，确保每个 `MCPTool` 持有独立 `policies` 列表，覆盖生成器与多页发现场景。
- **F8（预解析参数透传）**：`evaluate_tool_policy` 新增可选 `parsed_args: dict[str, Any] | None = None`（以 `is None` 判断，兼容空字典 `{}`），未传时保持原有单次解析与原生异常传播语义；无任何策略配置时仍走快速路径跳过解析与 Resolver。
- 无新增依赖，未修改 Core、Models、Providers、Built-in Tools 或 Skills 契约。

## 2. 验证证据

Review 逐行核对了 `tools/base.py`、`tools/function.py`、`tools/policy.py`、`mcp/tools.py`、`test_tools_policy.py`、`test_mcp_tools.py`、`test_tools_toolset.py` 与实施报告；未在审查环境独立重跑测试或查验 CI 原始日志。实现方报告的验证证据如下：

| 检查项 | 结果 |
| --- | --- |
| 本地 Agent 基础包 / 隔离包测试 | 各 91 passed, 43 skipped |
| 本地双 extra（`mcp` + `skills`）全仓测试 | 997 passed, 1 skipped |
| 静态检查 | Ruff lint 与 Agent `src`/`tests` 格式检查（50 文件）通过 |
| [三平台 CI #51408097743](https://github.com/lilislight/autoagent-next/actions/runs/51408097743) | Linux / macOS / Windows（Python 3.12）全部通过 |

## 3. 边界与后续

审批挂起、工具定义变更校验与模型非法参数分类由 Phase 8 编排层承接并已一并验收。
