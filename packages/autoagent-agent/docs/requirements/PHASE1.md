# Phase 1 需求与验收标准 — 模型与多模态契约（`models`）

## 1. 目标与背景

在 `autoagent-agent` 中实现一套**基础、精简、可扩展、厂商中立**的底层数据契约（`autoagent.agent.models`），作为 Phase 2（`providers`）、Phase 3（`tools`）及上层编排的基础。

> **说明**：此前一版过重的 `models/` 实现与 `jsonschema` 依赖已清理，请直接按本文档与 [DESIGN.md](../DESIGN.md) §4 从零实现精简版本。

本阶段与 `autoagent-core` 并行推进，**不依赖 `autoagent-core` 未完工能力，也不绑定任何第三方 Provider SDK**。

## 2. 核心原则（务必遵守）

1. **代码少且简洁**：只写必要的字段和标准 Pydantic v2 写法，避免过度抽象和防御性样板代码。
2. **不做重型验证与过滤**：
   - **不要**引入 `RefusalContent`（安全拒答直接放在 `LLMResponse.refusal: str | None`）。
   - **不要**引入 `FiniteFloat`、`StrictStr`/`StrictInt`/`StrictBool` 包装、递归 `NaN/Inf` 检查或 `pydantic_core` 直接导入。
   - **不要**引入 `StructuredContentModel` / `structured_content_present` 标记位（直接用 `structured_content: Any = None`）。
   - **不要**引入 `_RESERVED_OPTIONS` 跨厂商参数黑名单（参数过滤留给 Phase 2 各自的 Provider 适配器）。
   - **不要**引入 URL 解析器、MIME 正则校验、Base64 构造期解码校验。
   - **不要**引入 `jsonschema` 或 `referencing` 等额外依赖。
3. **保持扩展能力**：保留开放字符串 `protocol`、`LLMNativeData`、`LLMProviderItem`、`LLMProviderOptions`、`routing`、`provider_metadata` 与多模态 `LLMSource`/`LLMContent`，确保后续接入 OpenAI / Anthropic / Google Gemini 等适配器时无需改动本层模型。

## 3. 模块与公开契约范围

按以下 7 个精简子模块组织，并在 `src/autoagent/agent/models/__init__.py` 导出公开 API：

1. **`_base.py`**
   - `Model(BaseModel)`：`model_config = ConfigDict(frozen=True, extra="forbid")`。
2. **`content.py`**
   - `LLMNativeData(provider_id: str, protocol: str, payload: Any)`
   - `LLMSource`（按 `type` 判别）：`URLSource`、`DataSource`、`AssetSource`、`ProviderSource`
   - `LLMContent`（按 `type` 判别）：`TextContent`、`ImageContent`、`AudioContent`、`VideoContent`、`FileContent`
   - `LLMMediaContent = ImageContent | AudioContent | VideoContent | FileContent`
3. **`items.py`**
   - `LLMMessage`（`role: Literal["system", "developer", "user", "assistant"]`，`content` 非空）
   - `LLMToolCall`（`call_id`, `name`, `arguments: str`）
   - `LLMToolResult`（`call_id`, `name: str | None = None`, `content`, `structured_content: Any = None`, `is_error: bool = False`, `metadata: dict[str, Any]`）
   - `LLMReasoning`（`text`, `summary`, `signature`, `encrypted_content`, `redacted`）
   - `LLMProviderItem`（`provider_type`, `native`）
   - `LLMItem`（5 类判别联合）与 `LLMOutputItem`（除 `LLMToolResult` 外的 4 类判别联合）
4. **`llm.py`**
   - `LLMToolDefinition`、`LLMNamedToolChoice`、`LLMToolChoice`
   - `LLMReasoningOptions`
   - `LLMTextFormat`、`LLMJsonFormat`、`LLMJsonSchemaFormat`（含 `from_type(annotation, ...)`）、`LLMTextOutputFormat`
   - `LLMOutputOptions`（`modalities`, `text_format`, `audio: dict[str, Any] | None`, `image: dict[str, Any] | None`）
   - `LLMProviderOptions`（`protocol`, `provider_id`, `values`）
   - `LLMRequest`（仅保留最基本校验：`input` 非空、`tools` 中工具名不重复）
   - `LLMUsage`、`LLMFinishReason`
   - `LLMStructuredOutputError`
   - `LLMResponse`（含 `refusal: str | None = None`、`.text`/`.tool_calls`/`.reasoning`/`.media` 属性、以及带泛型签名的 `.parse(target_type: type[T]) -> T`，内部直接使用 `pydantic.TypeAdapter(target_type).validate_json(self.text)`）
5. **`streaming.py`**
   - `LLMStreamDelta`（`kind` 支持 `"text" | "reasoning" | "reasoning_summary" | "tool_arguments" | "audio" | "audio_transcript"`）
   - `LLMStreamItem`（若 `item` 为 `LLMMessage`，要求 `role == "assistant"`，与 `LLMResponse` 一致）
   - `LLMStreamCompleted`
   - `LLMStreamChunk`（按 `type` 判别）
6. **`embedding.py`**
   - `EmbeddingItem`（封装多模态 `content: tuple[LLMContent, ...]`）
   - `EmbeddingRequest`（`input` 支持单条或批量 `str | EmbeddingItem`，直接复用 `LLMProviderOptions`）
   - `EmbeddingVector`、`EmbeddingUsage`、`EmbeddingResponse`
7. **`tool.py`**
   - `ToolOutput(content=(), structured_content=None, is_error=False, metadata={})`

各模型字段详情以 [DESIGN.md](../DESIGN.md) §4 为准。

## 4. 验收标准

1. **依赖精简**：`packages/autoagent-agent/pyproject.toml` 仅保留 `autoagent-core` 与 `pydantic`；源码无 `pydantic_core`、`referencing` 等传递依赖的直接导入。
2. **代码精简**：`src/autoagent/agent/models/` 实现干净简洁，无多余的防御性校验与冗余模块；`src/autoagent/agent/__init__.py` 保持极简，不做 `import *`。
3. **测试覆盖**：单元测试简洁清晰，覆盖主要模型构造、JSON 往返（`model_dump(mode="json")` / `model_validate` / `model_validate_json`）、多模态与扩展字段、`LLMResponse` 便捷属性与 `.parse()`、`LLMStreamItem` 角色一致性，以及独立子进程下的 SDK 导入隔离检查。
4. **全部验证命令通过**：
   - `uv sync --all-packages`
   - `uv run pytest packages/autoagent-agent/tests`
   - `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests`
   - `uv run pytest`
   - `uv run ruff check .`
   - `uv run ruff format --check packages/autoagent-agent`
   - `uv build --package autoagent-agent`
5. **报告更新**：更新 `packages/autoagent-agent/docs/reports/REPORT-PHASE1-MODELS.md`，提交供 Review Agent 评审与负责人验收。
