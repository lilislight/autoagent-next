# Phase 1 实现与验证报告 — 模型与多模态契约（`models`）

## 1. 交付摘要

已在 `packages/autoagent-agent/src/autoagent/agent/models/` 下完成 Phase 1 全部模块实现，并同步更新设计文档、需求文档、依赖配置与单元测试：

- **设计及需求文档**：
  - `packages/autoagent-agent/docs/DESIGN.md`（补充第 4 节 `models` 完整契约）
  - `packages/autoagent-agent/docs/requirements/PHASE1.md`
  - `packages/autoagent-agent/docs/ROADMAP.md`
- **依赖与锁文件**：
  - `packages/autoagent-agent/pyproject.toml`（显式声明 `autoagent-core`、`pydantic>=2.11,<3`、`jsonschema>=4.23,<5`）
  - `uv.lock`（通过 `uv sync --all-packages` 自动更新）
- **源码实现（10 个模块）**：
  - `src/autoagent/agent/models/_base.py`：不可变 `Model`、严格标量别名（`NonEmpty`、`StrictStr`、`StrictInt`、`StrictBool`、`FiniteFloat`）、递归有限数检查、`StructuredContentModel`
  - `src/autoagent/agent/models/sources.py`：`URLSource`、`DataSource`、`AssetSource`、`ProviderSource`、`LLMSource`
  - `src/autoagent/agent/models/content.py`：开放协议 `LLMNativeData` 及 6 类内容块（`TextContent`、`ImageContent`、`AudioContent`、`VideoContent`、`FileContent`、`RefusalContent`）
  - `src/autoagent/agent/models/items.py`：`LLMMessage`、`LLMToolCall`、`LLMToolResult`（含可选 `name`）、`LLMReasoning`（含 `signature` 与 `redacted`）、`LLMProviderItem`
  - `src/autoagent/agent/models/llm.py`：厂商中立的 `LLMRequest`（顶层 `instructions`、`reasoning`、`parallel_tool_calls`、`stop_sequences`、`output_options` 含 `"image"` 模态）、`LLMUsage`（含 `cache_write_tokens`）、`LLMResponse`、`LLMProviderOptions`
  - `src/autoagent/agent/models/streaming.py`：判别联合 `LLMStreamDelta | LLMStreamItem | LLMStreamCompleted`
  - `src/autoagent/agent/models/structured.py`：`LLMStructuredOutputError`、`response_json`、`parse_response`、`validate_response`（拒绝拒绝态/截断/重复键/非有限数/远程 `$ref`）
  - `src/autoagent/agent/models/embedding.py`：支持文本、Token、多模态 `EmbeddingItem` 的 `EmbeddingRequest` 及 `EmbeddingResponse`
  - `src/autoagent/agent/models/tool.py`：`ToolOutput`
  - `src/autoagent/agent/models/__init__.py`（统一导出）与 `src/autoagent/agent/__init__.py`（保持仅导出 `__version__`）
- **单元测试（3 个文件，16 项用例）**：
  - `packages/autoagent-agent/tests/test_models_content.py`
  - `packages/autoagent-agent/tests/test_models_llm.py`
  - `packages/autoagent-agent/tests/test_models_structured_and_embedding.py`

## 2. 相对 V2 的主要改进（供评审重点核对）

1. **解除 OpenAI 协议锁定**：删除封闭的 `OpenAIProtocol` 枚举，`LLMNativeData.protocol`、`LLMProviderOptions.protocol`、`EmbeddingProviderOptions.protocol` 均改为开放 `NonEmpty`；工具名放宽至 `NonEmpty`，由各 Provider 适配器自行校验目标端点字符集与长度限制。
2. **补齐多厂商与多模态一等公民字段**：`LLMOutputOptions.modalities` 增加 `"image"` 并新增 `LLMImageOutput`；`LLMReasoning` 补齐 `signature` 和 `redacted`；`LLMRequest` 增加顶层 `instructions`、结构化 `LLMReasoningOptions`（`enabled`/`effort`/`budget_tokens`）、`parallel_tool_calls`、`stop_sequences`；`LLMToolResult` 补齐可选 `name`；`LLMUsage` 补齐 `cache_write_tokens`；`EmbeddingRequest` 通过 `EmbeddingItem` 支持多模态输入与 `task_type`。
3. **流式契约改为 Discriminated Union**：将 V2 单一 `LLMStreamChunk` 拆为 `LLMStreamDelta | LLMStreamItem | LLMStreamCompleted`，改善静态类型收窄。
4. **修复 V2 序列化与多模态重复解码问题**：取消 `revalidate_instances="always"` 并采用显式严格标量类型，使 `model_validate(obj.model_dump(mode="json"))` 直接无损往返，且已验证的 `DataSource` 嵌入外层消息时不再重复执行 `base64.b64decode`（已有单测覆盖）。

## 3. 实际验证结果

验证环境：Debian 12 x86_64，Python 3.12.16，`uv 0.13.12`（容器环境中需 `unset PYTHONPATH` 以避免系统 Python 3.11 路径干扰，并使用 `UV_SYSTEM_CERTS=true`）。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（更新 `uv.lock`） |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 16 passed |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 16 passed |
| 全量工作区测试 | `uv run pytest` | 345 passed（16 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | All checks passed |
| 代码格式检查（本包） | `uv run ruff format --check packages/autoagent-agent` | 19 files already formatted |
| 包构建 | `uv build --package autoagent-agent` | 成功生成 sdist 与 wheel |

> 说明：全仓库 `uv run ruff format --check .` 报告了 `packages/autoagent-core/docs/` 下 2 个既有 Markdown 文件的代码块格式差异；因 `autoagent-core` 由其他会话推进，本次未改动 `packages/autoagent-core/` 下任何文件。

## 4. 待评审关注点与未验证风险

- **静态类型检查工具**：当前仓库 dev 依赖未安装 `mypy`/`pyright`，因此未运行静态类型检查器；建议评审时结合类型标注核对 `parse_response` / `LLMResponse.parse` 与 `EmbeddingInput` 联合类型的静态推断体验。
- **`instructions` 与 `input` 中 `system`/`developer` 消息的共存语义**：当前同时允许顶层 `LLMRequest.instructions` 和 `input` 中的 `system`/`developer` 消息；合并顺序与兼容性策略需在 Phase 2（`providers`）设计中进一步明确。
- **尚未进入正式验收**：按仓库规范，本报告仅记录实现与验证证据，最终验收需经评审与负责人确认。
