# Phase 3.1 — Tool 基础能力最终验收

- 分支：`agent-rebuild`
- 日期：2026-12-10
- 需求基线：`b48e70f9caa1d70fccea2051918d1c7626bf9654`
- 最终代码基线：`85e2c46de952eaacf9bdfe630382d70917d37ffd`
- 状态：**代码审查通过，负责人确认验收。**

## 审查结论

实现符合 DESIGN §6、AD-004 与 PHASE3.1。Tool 为最小结构化 Protocol；FunctionTool 与 @tool 共用实现，构造期生成并复用 Pydantic 参数模型和 Schema，ainvoke 内完成参数解析、校验、执行、结果转换。实际 Python 参数类型（含嵌套 Pydantic Model/Enum）得到保留。同步直接执行、异步 await，普通工具异常转为错误 LLMToolResult，取消正常传播；复用已有 Models 与多模态内容契约。

仅新增 tools/base.py（14 行）、function.py（174 行）、__init__.py（6 行），源码合计 194 行。真实 Core Workflow 集成将 Tool.ainvoke 直接用作 Operator，并通过现有 HTTP Provider + ChatCompletionsAdapter 完成多轮工具调用与结果回传。未引入 PreparedToolCall、ToolContext、ToolSet、Policy、调度框架或新依赖；已验收 Models、Provider 和 Core 不变。

## 审查问题的最终处理

初轮审查提出 Python json.loads 默认接受 NaN/Infinity/-Infinity，建议限制 parse_constant。复议后撤销该阻塞意见：这是原生解析行为，单独禁止这些字面量并不能保证实际参数为有限浮点数（合法 JSON 字符串经 Pydantic 转换、指数溢出亦可能产生非有限值）。本阶段保持现有 Python JSON 与 Pydantic 原生转换语义，不增加统一非有限数值限制或递归校验框架。需要有限值的工具可自行声明 FiniteFloat 等约束。此处明确记录实际输入兼容边界；不宣称严格 RFC JSON 解析。输出普通 JSON 值仍沿用现有 allow_nan=False 转换规则，不要求修改代码。该决定不预设 Phase 3.3 的权限参数语义。

## 验证与限制

[实现报告](../reports/REPORT-PHASE3.1-TOOLS.md) 记录全工作区 720 项、Agent 单元及隔离包各 37 项通过（含 6 项 Phase 3.1 测试），全仓 lint、变更源码格式、包构建及 5 个 Example 通过。全仓格式检查仍有五处既有 Markdown 差异，未扩大修复范围。

Review Agent 核对全部新增源码、单元测试、跨包集成测试、Example、提交差异及实现报告；本次验收重新核对远程代码基线，未独立复跑完整测试、静态类型检查或真实 API 联调。Provider 集成基于 MockTransport，验证本地调用链而非真实服务兼容性。

## 后续

Phase 3.1 正式结束。Phase 3.2 ToolSet 与 Phase 3.3 独立权限策略待分别设计，不在本次验收中增加新接口或实现。
