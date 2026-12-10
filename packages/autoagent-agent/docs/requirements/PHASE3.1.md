# Phase 3.1 需求与验收 — Tool 基础能力

## 1. 目标与基线

基于 agent-rebuild 已验收 Phase 1 Models、Phase 2.1–2.3 Provider（验收提交 917db9e），按 [DESIGN.md](../DESIGN.md) §6 与 AD-004 实现精简、独立的 Tool 基础执行单元。使用现有 Models，不引入重复的工具定义、调用与结果 DTO。旧 agent 分支仅供参考，不恢复 PreparedToolCall 或过度抽象。

## 2. 交付与接口

新增 tools/__init__.py、base.py、function.py，公开 Tool、FunctionTool、tool。

- Tool 为结构化 Protocol，仅 definition: LLMToolDefinition（property）与 async ainvoke(call: LLMToolCall) -> LLMToolResult。
- FunctionTool(function, *, name=None, description=None) 从普通同步/异步函数（包括绑定方法、闭包）生成工具定义；@tool 为直接包装 FunctionTool 的便捷写法。
- 构造期读取签名、解析类型注解、生成并复用 Pydantic 参数模型与 JSON Schema；名称/描述默认函数名及 Docstring，显式覆盖优先。Schema 原样使用，不做厂商转换。
- 支持普通 positional-or-keyword、keyword-only、无参、默认值、无注解 Any、基本类型、list/dict、Optional/Union、Literal/Enum、Pydantic Model 等常用参数。暂缓 positional-only、*args、**kwargs。不支持签名或构造失败直接抛异常。

## 3. 执行语义

ainvoke 内完成 arguments JSON Object 解析、Pydantic 参数校验（允许正常类型转换与默认值，extra="forbid"）、按实际字段值构造 kwargs、调用函数、转换结果。嵌套模型/Enum 保持 Python 类型，不用 model_dump 降级成普通数据。无参数函数使用 {}。同步函数直接在当前线程执行，异步函数 await；不默认使用线程池或任务调度。每次调用中间状态独立。

复用 LLMToolResult，保留 call_id/name；成功 is_error=False。str 直接 TextContent；普通 JSON 标量/list/dict 转为 JSON 文本；Pydantic Model 使用 JSON 序列化；单个 LLMContent 或非空 list[LLMContent] 直接作为内容，保持顺序与 native。空 list 按普通 JSON 列表处理。暂不支持混合 Content 与其他值的列表或任意对象序列化；不使用 default=str 隐藏不支持的类型。

无效 JSON、非 Object、参数校验失败、普通函数异常与结果转换失败返回 is_error=True 的 ToolResult，含可读错误文本，不返回 traceback。任务取消及其他 BaseException 正常传播。构造期错误直接抛出。无需 ToolError、自定义结果映射、秘密扫描或通用 JSON 转换框架。

## 4. 明确不在本阶段

不实现 PreparedToolCall、prepare/execute_prepared、check_permission、ToolContext、ToolSet、Policy、MCP/Remote Tool、权限审批、Context 注入、执行事件、并行调度、Retry、Timeout、通用 Agent 编排。调用者选择正确 Tool；不在单个 Tool 内实现工具名称路由。权限参数事实及默认值/类型转换规则留待 Phase 3.3，不为此增加预处理契约。

不修改 Phase 1 Models、Phase 2 Provider、Core 或依赖，不引入预建基类/Registry/类型系统。真实用例若遇到既有契约缺口，报告最小复现和建议，不自行修改既有契约。外部 LLM 参数应校验，可信内部状态不重复检查。

## 5. 验收证据

| 验收项 | 最小证据 |
| --- | --- |
| 工具定义 | 普通同步/异步函数、@tool、显式名称/描述、默认值、无参、keyword-only、未注解参数及嵌套 Pydantic 类型的 Schema |
| 参数与执行 | JSON Object → 实际 kwargs；类型转换、默认值、嵌套模型/Enum 类型保持；无参数；绑定方法或闭包；同步与异步函数均执行成功 |
| 结果 | 文本、JSON 标量/list/dict、Pydantic Model、单个和多个 LLMContent（含图片/native）、空列表；call_id/name 保留 |
| 错误 | 非法 JSON、非 Object、缺参/额外参数/类型不匹配、普通函数异常、不能序列化的返回值；返回错误 ToolResult 且不执行无效参数；取消正常传播；不支持签名构造报错 |
| Core 与 Provider | 使用真实 Workflow/Invocation/Operator 和 Tool.ainvoke，现有 HTTPLLMProvider + 一个标准 Adapter 通过 MockTransport 实际完成两轮工具调用；Tool.definition 放入 LLMRequest.tools，验证 ToolCall 与 ToolResult 回传关联，不手工伪造工具执行结果 |
| 并发及 Example | 多个异步调用不串扰；可运行离线 Example 展示 FunctionTool/@tool 及真实 Core 多轮调用 |

测试以典型真实调用为主，不为所有 Python 特殊签名或用户代码误用穷举测试。不要求真实 API 凭证或不同模型兼容性测试。跨包集成测试放根 tests/。

## 6. 交付

遵守根与包级 AGENTS.md，运行：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行新增 Example；既有无关 Markdown 格式差异如实记录，不扩大范围。不规定代码行数或测试数量。

编写 docs/reports/REPORT-PHASE3.1-TOOLS.md，记录实现范围、测试结果、Example、已知限制及未验证事项。不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews 或 AGENTS.md，不自行标记验收。提交并 push agent-rebuild，不合并其他分支。
