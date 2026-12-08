# Phase 1 需求与验收标准 — 模型与多模态契约（`models`）

## 1. 目标

在 `autoagent-agent` 中实现一套**厂商中立、可序列化、面向多模态与多协议扩展**的底层数据契约（`autoagent.agent.models`），作为后续 Phase 2（`providers`）、Phase 3（`tools`）及上层编排的基础。

本阶段与 `autoagent-core` 并行推进，**不依赖 `autoagent-core` 未完工能力，也不绑定任何第三方 Provider SDK**。

## 2. 功能范围

实现以下子模块并在 `autoagent.agent.models` 统一导出公开 API：

1. **`_base.py`**：不可变基础模型 `Model`、严格标量类型别名（`NonEmpty`、`StrictStr`、`StrictInt`、`StrictBool`、`FiniteFloat`）、递归有限数检查、以及 `StructuredContentModel`。
2. **`sources.py`**：`URLSource`、`DataSource`、`AssetSource`、`ProviderSource` 与判别联合 `LLMSource`。
3. **`content.py`**：开放协议 `LLMNativeData`、`TextContent`、`ImageContent`、`AudioContent`、`VideoContent`、`FileContent`、`RefusalContent` 及联合类型 `LLMContent`、`LLMMediaContent`。
4. **`items.py`**：`LLMMessage`、`LLMToolCall`、`LLMToolResult`（含可选 `name`）、`LLMReasoning`（含 `signature` 与 `redacted`）、`LLMProviderItem` 及联合类型 `LLMItem`、`LLMOutputItem`。
5. **`llm.py`**：`LLMToolDefinition`、`LLMNamedToolChoice`、`LLMToolChoice`、`LLMTextFormat`、`LLMJsonFormat`、`LLMJsonSchemaFormat`、`LLMTextOutputFormat`、`LLMReasoningOptions`、`LLMAudioOutput`、`LLMImageOutput`、`LLMOutputOptions`（含 `"image"` 模态）、`LLMProviderOptions`（开放 `protocol`）、`LLMRequest`（含顶层 `instructions`、`reasoning`、`parallel_tool_calls`、`stop_sequences`）、`LLMUsage`（含 `cache_write_tokens`）、`LLMFinishReason`、`LLMResponse`。
6. **`streaming.py`**：判别联合流式契约 `LLMStreamDelta`、`LLMStreamItem`、`LLMStreamCompleted` 及 `LLMStreamChunk`。
7. **`structured.py`**：`LLMStructuredOutputError`、`response_json`、`parse_response`、`validate_response`（拒绝拒绝态/截断/重复键/非有限数/远程 `$ref`）。
8. **`embedding.py`**：`EmbeddingItem`（多模态向量输入）、`EmbeddingProviderOptions`、`EmbeddingRequest`（文本/Token/多模态单条与批量、`task_type`）、`EmbeddingVector`、`EmbeddingUsage`、`EmbeddingResponse`。
9. **`tool.py`**：`ToolOutput`。

## 3. 关键设计约束

- **去厂商锁定**：不出现 `OpenAIProtocol` 等单厂商封闭枚举；协议标识、工具名字符集、音频/图像输出参数、推理预算与签名均保持跨厂商通用。
- **JSON 互操作与性能**：`model_validate(obj.model_dump(mode="json"))` 与 `model_validate_json(obj.model_dump_json())` 均能直接无损往返；已构造的不可变实例（含大 `DataSource`）不再因组合进外层模型而重复全量解码 Base64。
- **包装与导入隔离**：`import autoagent.agent` 和 `import autoagent.agent.models` 不导入任何 Provider SDK；`autoagent/agent/__init__.py` 保持极简，不做全量 `import *`。

## 4. 验收标准

1. `packages/autoagent-agent/src/autoagent/agent/models/` 全部模块实现完成且公共 API 有完整类型注解。
2. 单元测试覆盖全部公开契约、边界校验、多模态与跨厂商字段、结构化输出安全校验、JSON 往返及导入隔离。
3. 通过以下验证命令：
   - `uv sync --all-packages`
   - `uv run pytest packages/autoagent-agent/tests`
   - `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests`
   - `uv run pytest`
   - `uv run ruff check .`
   - `uv run ruff format --check .`
   - `uv build --package autoagent-agent`
4. 在 `packages/autoagent-agent/docs/reports/` 下提交中文实现与验证报告，供后续评审与负责人验收。
