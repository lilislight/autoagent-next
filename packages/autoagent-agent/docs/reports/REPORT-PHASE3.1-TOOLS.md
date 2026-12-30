# Phase 3.1 实现与验证报告 — Tool 基础能力（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 3.1 `Tool` / `FunctionTool` / `@tool` 实现及真实 `autoagent-core` + `HTTPLLMProvider` 多轮集成验证，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`b48e70f`（基于已验收 Phase 1 / Phase 2.1–2.3 提交 `917db9e`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §6、[DECISIONS.md](../DECISIONS.md) AD-004、[PHASE3.1.md](../requirements/PHASE3.1.md)。

---

## 1. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §6 与 [PHASE3.1.md](../requirements/PHASE3.1.md)，仅新增 `packages/autoagent-agent/src/autoagent/agent/tools/` 下 3 个文件，未修改已验收的 Phase 1 Models、Phase 2 Provider 基础设施及 Adapters、`packages/autoagent-core/`、`pyproject.toml`、`uv.lock`、`src/autoagent/agent/__init__.py` 或任何只读文档；未新增任何依赖。

### 1.1 源码结构（3 个文件，合计 194 行）

| 文件 | 行数 | 职责与公开契约 |
| --- | ---: | --- |
| `src/autoagent/agent/tools/base.py` | 14 | `Tool(Protocol)`：结构化协议，仅定义只读 `definition -> LLMToolDefinition` 属性与 `async ainvoke(call: LLMToolCall) -> LLMToolResult`，无 `runtime_checkable` 或强制继承 |
| `src/autoagent/agent/tools/function.py` | 174 | `FunctionTool(function, *, name=None, description=None)` 与 `@tool` 便捷装饰器：构造期通过 `inspect.signature`、`typing.get_type_hints` 与 Pydantic `create_model(..., ConfigDict(extra="forbid"))` 一次生成参数模型与 `LLMToolDefinition`；`ainvoke` 内完成 JSON Object 解析、Pydantic 校验、保留真实 Python 类型的 kwargs 调用与结果转换 |
| `src/autoagent/agent/tools/__init__.py` | 6 | 仅导出 `FunctionTool`、`Tool`、`tool` |

### 1.2 实现语义与范围遵守

- **构造期签名与 Schema**：默认函数名与 `inspect.getdoc(function)`（无 Docstring 为 `None`），支持显式 `name`/`description` 覆盖；支持同步/异步函数、绑定方法、闭包、普通位置/关键字参数、`keyword-only`、无参、默认值、无注解（`Any`）、`list`/`dict`/`Optional`/`Union`/`Literal`/`Enum` 与嵌套 Pydantic `BaseModel`。不支持的签名（`positional-only`、`*args`、`**kwargs`）或非 callable 在构造期直接抛 `TypeError`。参数 JSON Schema 直接使用 Pydantic 原生 `model_json_schema()`，不做厂商特定 strict 改写。
- **执行与参数边界**：`ainvoke` 直接解析 `call.arguments`（要求 JSON Object），经参数模型校验（允许正常类型转换与默认值，拒绝额外未知字段），通过 `getattr(validated, name)` 取实际 Python 值传入 `function(**kwargs)`（保留嵌套 `BaseModel`/`Enum`，不用 `model_dump()` 降级）；同步函数在当前线程直接执行，异步函数 `await`；单次调用状态完全局部化，支持并发调用。
- **结果转换与错误边界**：统一返回 `LLMToolResult`，沿用 `call.call_id` 与 `call.name`；`str` 原样转单个 `TextContent`，JSON 标量/`None`/普通 `list`/`dict`（含空列表 `"[]"`）转 JSON 文本，Pydantic `BaseModel` 用 `model_dump_json()`，单个 `LLMContent` 或非空 `list[LLMContent]` 原样返回并保留顺序与 `native`。无效 JSON、非 Object、校验失败、普通 `Exception` 与不可转换返回值（如任意对象、混杂 `LLMContent` 与普通值的列表、`NaN`）均转为可读 `is_error=True` 的 `LLMToolResult`（无 traceback，无 `default=str` 掩盖）；`asyncio.CancelledError` 等 `BaseException` 自然传播。
- **严格排除范围外内容**：未实现 `PreparedToolCall`、`prepare`/`execute_prepared`、`ToolContext`、`ToolSet`、Policy、MCP/Remote Tool、审批、并行调度、Retry/Timeout 或通用 Agent 编排。

---

## 2. 测试覆盖、Core 集成证据与示例

1. **Tool 单元测试（`packages/autoagent-agent/tests/test_tools_function.py`，6 项用例）**：
   - 工具定义生成与覆盖：覆盖 `@tool`、`FunctionTool`、同步/异步函数、显式 `name`/`description`、无 Docstring、默认值、无参、`keyword-only`、无注解 `Any`、`Literal`/`Enum`/`list`/`dict` 及嵌套 Pydantic `BaseModel` 的原生 Schema 与复用。
   - 参数校验与执行：验证类型转换、默认值、嵌套 `BaseModel`/`Enum` 真实 Python 类型保留、无参 `{}`、同步同线程执行、异步 `await`、绑定方法与闭包。
   - 结果转换：`str`、`int`/`float`/`bool`/`None`、空列表 `[]`、普通 `list`/`dict`、Pydantic `BaseModel`、单个 `ImageContent`（含 `native`）与 `[TextContent, ImageContent]`，确认 `call_id`/`name`/`is_error=False` 保留。
   - 错误与取消边界：覆盖非法 JSON、非 Object、缺参、额外字段、类型不匹配（且确认无效参数不执行 handler）、函数抛 `RuntimeError`（无 traceback）、不可序列化返回值（`object()`、混合列表、`NaN`）、`asyncio.CancelledError` 正常传播及不支持签名（`positional-only`/`*args`/`**kwargs`）构造期抛 `TypeError`。
   - 并发与导入隔离：并发 `asyncio.gather` 调用同一 `FunctionTool` 无串扰；独立子进程验证导入 `autoagent.agent` 与 `autoagent.agent.models` 不触发 `tools` 加载，`tools.__all__` 精确导出 3 个符号。
2. **真实 Core + Provider + Tool 跨包集成测试（`tests/test_tools_core_integration.py`）**：
   - 将 `@tool` 生成的 `get_weather.definition` 直接放入 `LLMRequest.tools`，并将 `get_weather.ainvoke` 直接作为 `autoagent.core.Operator` 处理函数接入真实 `Workflow`/`Invocation`，结合 `HTTPLLMProvider(ChatCompletionsAdapter())` + `httpx.MockTransport` 完成两轮工具调用，断言 Turn 1 发送了真实工具 Schema，Turn 2 收到真实工具执行产出的 `role="tool"` JSON 结果且 `tool_call_id` 精确匹配。
3. **可直接运行的离线 Example（`packages/autoagent-agent/examples/tools_core_workflow.py`）**：
   - 展示同步 `FunctionTool` 直接调用，以及异步 `@tool` 与 `HTTPLLMProvider(ChatCompletionsAdapter())` 在真实 Core Workflow 中的两轮工具调用闭环。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 无依赖与 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（37 passed, 0 warnings） | Phase 1 (9) + Phase 2.1 (10) + Phase 2.2 (7) + Phase 2.3 (5) + Phase 3.1 (6) |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（37 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（720 passed, 0 warnings） | 37 项 agent + 7 项根 `tests/` Core 集成 + 676 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（37 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 5 个示例 | 全部通过（exit 0, 0 warnings） | 含新增 `tools_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制与未验证事项

1. **阶段范围边界**：本阶段仅实现单个工具基础执行能力；工具集合管理（`ToolSet`）、权限策略（`ToolPolicy` 及有效参数事实语义）、MCP/Remote Tool、审批与并行调度留待后续 Phase 3.2/3.3 及编排阶段。
2. **签名支持边界**：暂缓 `positional-only`（`/`）、`*args` 与 `**kwargs` 签名；不提供面向 `from __future__ import annotations` 下函数局部前向注解的栈帧回退解析。
3. **返回值转换边界**：不支持普通 `list`/`dict` 内嵌非 JSON 对象或混合 `LLMContent` 与普通值的列表；多模态 `LLMContent` 返回值由下游 Provider Adapter 决定协议是否支持。
4. **未验证事项**：仓库未配置独立静态类型检查器（`mypy`/`pyright`），未执行独立静态类型检查；Core + Provider 集成测试基于 `httpx.MockTransport` 离线验证，未调用真实远端 API。
5. **验收状态**：本报告仅记录实际实现与验证结果，不代表 Phase 3.1 已验收；提交至 `agent-rebuild` 分支供评审与项目负责人确认。
