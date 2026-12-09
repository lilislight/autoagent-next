# Phase 3 实现评审 — 工具与权限策略（`tools`）

- 日期：2026-12-09
- 评审范围：`agent` 分支 `e5d97e5`（设计）与 `da37d0e`（实现），对应 `packages/autoagent-agent/src/autoagent/agent/{models,providers,tools}/`、`examples/`、`tests/` 及 `docs/reports/REPORT-PHASE3-TOOLS.md`。
- 结论：**设计与主路径实现通过，建议清理以下小问题（R1–R4）后进入最终验收。**

## 1. 验证复核

本地复跑结果均通过，与实现报告一致：

- `packages/autoagent-agent/tests`：`129 passed`（包隔离模式同样 `129 passed`）
- 全工作区测试：`458 passed`（`autoagent-agent` 129 + `autoagent-core` 329）
- `ruff check` 与 `ruff format --check`（Agent 源码/测试/示例 40 文件）：全过
- 6 个 `examples/*.py`（`-W error`）：全部退出码 `0`
- 边界检查：零新增第三方依赖，未修改 `packages/autoagent-core/`

整体架构克制：`ToolOutput` 与 `LLMToolResult` 冗余字段清理彻底，`ToolSet` 保持纯集合，`Policy` 实例绑定与 `PreparedToolCall` 单次准备复用清晰，与 `autoagent-core` 完全解耦。

## 2. 评审发现与修改建议

| 编号 | 级别 | 位置 | 问题描述 | 建议处理 |
| --- | --- | --- | --- | --- |
| R1 | 建议修复 | `src/autoagent/agent/tools/policy.py:444-452` | `ToolPolicy._evaluate_with_details` 残留 `except TimeoutError:` 返回 `deny`，但当前使用标准库 `re.Pattern.search`，永远不会抛出 `TimeoutError`，属于从 V2 `regex` 库迁入的死代码，易造成“已有正则超时保护”的误解。 | 删除死代码分支；不可信正则的 ReDoS 防护继续保留在文档/报告的风险说明中。 |
| R2 | 建议修复 | `src/autoagent/agent/tools/policy.py:99-105` | `_same_json` 使用 `json.dumps` 字符串比对，导致 `1` 与 `1.0`（以及 `-0.0` 与 `0.0`）在 `equals` / `not_equals` / `in` / `not_in` / `contains` 中判定为不等，而同文件 `lt`/`lte`/`gt`/`gte` 按数值比较（`1 <= 1.0` 为 `True`），同一引擎内 JSON 数值语义不一致。 | 改为按 JSON 值递归比较：严格区分 `bool` 与 `int`/`float`，`int`/`float` 之间按数值相等比较（`1 == 1.0`），并补对应单测。 |
| R3 | 轻度 | `src/autoagent/agent/tools/tool.py:289-313` | `_build_input_model` 处理 `_` 前缀或 `BaseModel` 保留名参数时，若用户通过 `Annotated[T, Field(alias="custom")]` 指定了别名，因 `parameter.default` 非 `FieldInfo`，会走 `else` 分支附加 `Field(alias=parameter.name)` 覆盖掉 `Annotated` 中的自定义 `alias`。 | 检查 `Annotated` 元数据中是否已含带 `alias` 的 `FieldInfo`，已有则不覆盖，并补单测。 |
| R4 | 轻度 | `src/autoagent/agent/tools/tool.py:595-611` | `prepare_tool_call` 对自定义非 `FunctionTool` 的 `tool_obj.prepare(call)` 返回值只校验了 `_tool` 身份，未校验 `prepared.tool_name == tool_name` 与 `prepared.call == call`。 | 补齐一致性校验，避免自定义 `prepare` 返回错位调用。 |
| R5 | 备注（不强制修改） | `src/autoagent/agent/tools/tool.py:218-231` | `_resolve_param_type_hints` 在 `NameError` 时沿 `frame.f_back` 向上扫调用栈收集 `f_locals` 以兼容 `from __future__ import annotations` 下的局部类。当前仅作 fallback 可接受，后续留意避免意外拾取外层无关同名变量即可。 | 保持现状，无需改动。 |

## 3. 回归要求

修复 R1–R4 并补充对应单元测试后，复跑 `uv run pytest`、`uv run ruff check .`、`uv run ruff format --check`（Agent 代码/测试/示例）及全部 `examples/*.py` 即可进入 Phase 3 最终验收。
