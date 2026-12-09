# Phase 1 实现与验证报告 — 模型与多模态契约（`models`）

> 本报告记录按精简版 [PHASE1.md](../requirements/PHASE1.md) 与 [DESIGN.md](../DESIGN.md) §4 从零重新实现 `autoagent.agent.models` 的交付内容与实测验证结果（此前初版过重实现及 `jsonschema` 依赖已在提交 `a94a78a` 中清理，初版审查记录见 [PHASE1-REVIEW.md](../reviews/PHASE1-REVIEW.md)）。

## 1. 交付摘要

在 `packages/autoagent-agent/src/autoagent/agent/models/` 下按 7 个精简子模块 + 顶层导出文件完成全部 Phase 1 公开契约实现，未修改 `pyproject.toml`、`uv.lock`、`src/autoagent/agent/__init__.py` 或任何设计/需求/评审/路线图文档：

- **依赖状态**：`packages/autoagent-agent/pyproject.toml` 仅声明 `autoagent-core` 与 `pydantic>=2.11,<3`；源码未直接导入 `pydantic_core`、`referencing`、`jsonschema` 或任何第三方 Provider SDK。
- **源码实现（共 8 个文件，682 行）**：
  - `src/autoagent/agent/models/_base.py`：`Model(BaseModel)`（`ConfigDict(frozen=True, extra="forbid")`）。
  - `src/autoagent/agent/models/content.py`：`LLMNativeData`、`LLMSource`（`URLSource`、`DataSource`、`AssetSource`、`ProviderSource`）、`LLMContent`（`TextContent`、`ImageContent`、`AudioContent`、`VideoContent`、`FileContent`）与 `LLMMediaContent`。
  - `src/autoagent/agent/models/items.py`：`LLMRole`、`LLMMessage`（`content` 非空）、`LLMToolCall`（保留原始 `arguments: str`）、`LLMToolResult`（含可选 `name` 与 `structured_content: Any = None`）、`LLMReasoning`（明文/摘要/签名/密文/脱敏）、`LLMProviderItem`、`LLMOutputItem` 与 `LLMItem`。
  - `src/autoagent/agent/models/llm.py`：`LLMToolDefinition`、`LLMNamedToolChoice`、`LLMToolChoice`、`LLMReasoningOptions`、`LLMTextFormat`、`LLMJsonFormat`、`LLMJsonSchemaFormat`（含基于 `pydantic.TypeAdapter` 的 `from_type`）、`LLMTextOutputFormat`、`LLMModality`、`LLMOutputOptions`、`LLMProviderOptions`、`LLMRequest`（仅检查 `input` 非空与工具名唯一）、`LLMUsage`、`LLMFinishReason`、`LLMStructuredOutputError` 与 `LLMResponse`（含 `refusal`、assistant 角色校验、`.text`/`.tool_calls`/`.reasoning`/`.media` 属性与泛型 `.parse(target_type: type[T]) -> T`）。
  - `src/autoagent/agent/models/streaming.py`：`LLMStreamDeltaKind`、`LLMStreamDelta`、`LLMStreamItem`（与 `LLMResponse` 一致的 assistant 角色校验）、`LLMStreamCompleted` 与 `LLMStreamChunk`。
  - `src/autoagent/agent/models/embedding.py`：`EmbeddingItem`、`EmbeddingInput`、`EmbeddingRequest`（支持单条/批量 `str` 与 `EmbeddingItem`，直接复用 `LLMProviderOptions`）、`EmbeddingVector`、`EmbeddingUsage` 与 `EmbeddingResponse`。
  - `src/autoagent/agent/models/tool.py`：`ToolOutput`。
  - `src/autoagent/agent/models/__init__.py`：统一导出全部公开符号；`src/autoagent/agent/__init__.py` 保持仅导出 `__version__`。
- **单元测试（3 个文件，14 项用例）**：
  - `packages/autoagent-agent/tests/test_models_content_and_items.py`：基类冻结与 `extra="forbid"`、多模态 `LLMSource`/`LLMContent` 与 `DataSource` 不解码构造、平铺 `LLMItem` 与 `ToolOutput` 的 JSON 往返、`LLMMessage` 空内容拒绝。
  - `packages/autoagent-agent/tests/test_models_llm_and_streaming.py`：`LLMRequest` 往返与基础校验、`LLMJsonSchemaFormat.from_type`（模型与泛型）、`LLMResponse` 便捷属性/往返/角色约束、`.parse()` 正常与拒绝/空文本/非法 JSON/Schema 不匹配路径、`LLMStreamChunk` 往返与 `LLMStreamItem` 角色一致性。
  - `packages/autoagent-agent/tests/test_models_embedding_and_packaging.py`：`EmbeddingRequest` 单条/批量/混合输入往返与空输入拒绝、`EmbeddingResponse`（浮点与 Base64 向量）往返、独立子进程下的顶层与 `models` SDK 导入隔离检查。

## 2. 需求对齐核对

- 未引入 `RefusalContent`，拒答由 `LLMResponse.refusal: str | None` 表达。
- 未引入 `FiniteFloat`、`Strict*` 包装、递归 `NaN/Inf` 检查或 `pydantic_core` 直接导入。
- 未引入 `StructuredContentModel` / `structured_content_present` 标记位。
- 未引入 `_RESERVED_OPTIONS` 跨厂商参数黑名单，协议专属参数过滤留给 Phase 2 适配器。
- 未引入 URL 解析器、MIME 正则校验、Base64 构造期解码或 `jsonschema`/`referencing` 依赖。
- `LLMResponse.output` 与 `LLMStreamItem.item` 均统一要求 `LLMMessage.role == "assistant"`；`LLMResponse.parse()` 仅捕获 `pydantic.ValidationError` 并包装为 `LLMStructuredOutputError`（保留 `__cause__`），不吞掉非校验期异常。

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64（kernel `7.0.0-44-generic`），`CPython 3.12.16`，`uv 0.13.12`，`pydantic 2.14.4`，`pytest 9.2.0`，`ruff 0.17.6`。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（14 个包均已同步，无锁文件变动） |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（14 passed） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（14 passed） |
| 全量工作区测试 | `uv run pytest` | 通过（343 passed：14 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | 通过（All checks passed） |
| 代码格式检查（源码与测试） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests` | 通过（12 files already formatted） |
| 代码格式检查（整包目录） | `uv run ruff format --check packages/autoagent-agent` | 未通过：仅报告既有只读评审文档 `docs/reviews/PHASE1-REVIEW.md:153` 的 Python 代码块换行风格差异（其余 18 个文件全部通过） |
| 包构建 | `uv build --package autoagent-agent` | 通过（生成 `dist/autoagent_agent-0.1.0.tar.gz` 与 `dist/autoagent_agent-0.1.0-py3-none-any.whl`） |

## 4. 已确认事项、未验证风险与建议

- **已确认事项（非源码问题）**：`ruff 0.17.6` 会格式化 Markdown 内的 Python 代码块，因此 `uv run ruff format --check packages/autoagent-agent` 报告既有文件 `packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md` 第 153 行（`async def llm_call(...) -> LLMResponse:\n    ...` 可折叠为单行）存在格式差异。按仓库 `AGENTS.md` 角色权限，Coding Agent 不得修改 `docs/reviews/` 下的历史评审文档，故未改动该文件，建议由授权角色在后续文档整理或 Ruff 配置中统一处理。
- **未验证风险**：当前仓库 `dev` 依赖未包含 `mypy` / `pyright`，因此未执行独立静态类型检查器；`LLMResponse.parse[T](target_type: type[T]) -> T` 与 PEP 695 `type` 别名在各主流类型检查器下的推断行为尚未实测。
- **验收状态**：本报告仅记录实现与验证事实，不代表 Phase 1 已验收；提交供 Review Agent 评审及项目负责人确认。
