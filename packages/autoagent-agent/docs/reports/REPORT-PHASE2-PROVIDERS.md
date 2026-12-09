# Phase 2 实现与验证报告 — Provider 适配层（`providers`）

> 本报告记录按 [DESIGN.md](../DESIGN.md) §5、[PHASE2.md](../requirements/PHASE2.md)、[DECISIONS.md](../DECISIONS.md) 以及实现审查报告 [PHASE2-IMPLEMENTATION-REVIEW.md](../reviews/PHASE2-IMPLEMENTATION-REVIEW.md) §6 确认口径完成 `autoagent.agent.providers` 实现与 R1–R9 审查修复的交付内容、协议边界、实测验证结果与未验证风险。

## 1. 交付摘要

在 `packages/autoagent-agent/src/autoagent/agent/providers/` 下完成了基于原生 `httpx` 的轻量 Provider 适配层及全部 R1–R9 审查修复，未修改 Phase 1 Models、`src/autoagent/agent/__init__.py`、`packages/autoagent-core/` 或任何设计/决策/需求/评审/路线图文档：

- **依赖与锁文件**：
  - `packages/autoagent-agent/pyproject.toml` 声明运行时依赖 `httpx>=0.28,<1`（不引入 `openai`、`anthropic`、`litellm` 等厂商 SDK，也不引入 `jsonschema`），已通过 `uv sync --all-packages` 锁定 `httpx==0.29.0`。
- **源码实现（`src/autoagent/agent/providers/`，共 9 个文件）**：
  - `errors.py`：轻量统一错误层次（`ProviderError`、`ProviderNetworkError`、`ProviderTimeoutError`、`ProviderAPIError`、`ProviderProtocolError`、`ProviderUnsupportedError`），保留 `provider_id`、`protocol`、`status_code`、`request_id`、`error_code`、`error_type`、`retryable` 及原始异常链。
  - `sse.py`：与厂商无关的增量 UTF-8 SSE 解析器（`SSEEvent`、`SSEParser`、`iter_sse_events`）。
  - `base.py`：行为接口 `LLMProvider`、`EmbeddingProvider`，无状态适配器协议 `LLMAdapter`、`EmbeddingAdapter`，请求描述 `HTTPRequestSpec` 与 `merge_provider_options`。
  - `http.py`：`HTTPLLMProvider` 与 `HTTPEmbeddingProvider`（保持默认 `timeout=None` 不变；使用 `httpx.Headers` 做大小写不敏感 Header 合并；脱敏覆盖 `api_key`、连接/注入 Client 的认证 Header 以及 `base_url` 内嵌凭证，并覆盖 HTTP 错误、2xx 远端失败、网络/超时错误及 `repr`）。
  - `_openai_common.py`：OpenAI 兼容错误解析、匿名连接/跨连接 `ProviderSource` 与 `LLMNativeData` 身份校验、以及 `strict=True` 轻量纯函数 `prepare_strict_json_schema`。
  - `openai_chat.py`、`openai_responses.py`、`openai_embeddings.py`：首批三个无状态协议 Adapter。
  - `__init__.py`：统一导出全部公开符号；`src/autoagent/agent/__init__.py` 保持仅导出 `__version__`。
- **离线单元测试（5 个 Provider 测试文件，53 项 Provider 用例；本包总计 67 项用例）**：
  - `tests/test_providers_sse.py`（2 项）
  - `tests/test_providers_openai_chat.py`（15 项）
  - `tests/test_providers_openai_responses.py`（13 项）
  - `tests/test_providers_embeddings_lifecycle_and_errors.py`（6 项）
  - `tests/test_providers_review_regressions.py`（17 项，专门覆盖 R1–R9 全部回归场景）

## 2. 审查修复记录（R1–R9 对照 §6 确认口径）

| 审查项 | 修复内容 | 回归测试覆盖 |
| --- | --- | --- |
| **R1**（Chat 多候选） | Chat 非流式 `len(choices) > 1` 或 `choice.index != 0`、流式多候选或 `choice.index != 0` 直接抛 `ProviderUnsupportedError`；不禁止原生 `provider_options` 中的 `n`，保留合法单候选与 usage-only 事件 | `test_r1_chat_rejects_multi_candidate_responses_and_streams` |
| **R2**（非终态响应） | Responses `queued`/`in_progress` 抛 `ProviderUnsupportedError`，`cancelled` 或缺失/非法 `status` 抛 `ProviderProtocolError`；流式 `response.completed`/`response.incomplete` 校验内部 `status` 一致性，`response.cancelled` 抛 `ProviderProtocolError`；Chat 非流式缺失 `finish_reason` 抛 `ProviderProtocolError` | `test_r2_responses_rejects_non_terminal_and_missing_status`、`test_r2_responses_stream_inconsistent_terminal_and_chat_missing_finish_reason` |
| **R3**（`reasoning.enabled`） | Chat 与 Responses 对 `enabled=False` 或 `enabled=True` 且无 `effort` 明确抛 `ProviderUnsupportedError`，不再静默忽略；`enabled=True` 搭配 `effort` 正常映射 `effort`，全 `None` 为空操作 | `test_r3_reasoning_enabled_validation_and_valid_combinations` |
| **R4**（音频 MIME 与流式 Base64） | 按响应格式或实际发送配置（含 `provider_options` 覆盖）解析音频 `mime_type`；新增 `_combine_base64_chunks` 兼容多段含 padding 的独立 Base64 音频帧按字节拼接与连续流分片，保证普通与流式解码字节一致 | `test_r4_audio_mime_and_padded_streaming_base64_aggregation` |
| **R5**（匿名连接保护） | 普通调用继续允许 `provider_id=None`；涉及连接专属 `ProviderSource`、`LLMNativeData` 或 `encrypted_content` 回放时若当前 Provider 为匿名则明确抛 `ProviderUnsupportedError`；匿名解码不再以 `protocol` 作为伪连接 ID | `test_r5_anonymous_connection_blocks_connection_scoped_replay` |
| **R6**（`strict=True` Schema 兼容） | 新增轻量纯函数 `prepare_strict_json_schema`，仅在 `LLMJsonSchemaFormat(strict=True)` 或 `LLMToolDefinition(strict=True)` 时对发送副本中的 `type == "object"` 节点补全 `additionalProperties: false`；不修改原始 Schema，不处理 `strict=False` 与 `provider_options` 原生覆盖 | `test_r6_strict_schema_adds_additional_properties_false_without_mutating_input` |
| **R7**（未知内容保留与 Chat 分组） | Responses `message.content` 中的未知内容块以 `LLMProviderItem(provider_type="message.content.<type>", ...)` 保留（覆盖普通与流式 `output_item.done`），不静默丢失；保留 `function_call`/`tool_calls` 额外协议字段；Chat 输入遇到连续独立 `LLMMessage(role="assistant")` 时先 flush，不再强行拼接 | `test_r7_responses_preserves_unknown_message_content_and_tool_call_extras`、`test_r7_chat_flushes_consecutive_assistant_messages_but_groups_same_turn` |
| **R8**（Header 大小写与凭证脱敏） | 改用 `httpx.Headers` 大小写不敏感合并，消除重复认证 Header；脱敏覆盖 `api_key`、连接/Client 认证 Header 与 `base_url` 内嵌密码，覆盖 `repr`、HTTP 错误、2xx 远端失败、网络/超时错误及错误附加字段 | `test_r8_case_insensitive_headers_and_credential_redaction`、`test_r8_redacts_secrets_in_responses_2xx_failed_payload` |
| **R9**（Chat 流式/非流式一致性） | 抽取共享终态解码 `_build_response_from_message`；流式补齐 `tool_calls` 的 `index`/`call_id`/`name`/`arguments` 校验（畸形抛 `ProviderProtocolError`）与 `annotations` 保留，保证语义等价的 JSON 与 SSE 返回完全一致的 `LLMResponse` | `test_r9_chat_streaming_and_non_streaming_equivalence_and_tool_validation` |
| **Timeout** | 保持 `HTTPLLMProvider` / `HTTPEmbeddingProvider` 默认 `timeout=None` 不变 | 既有测试保持通过 |

## 3. 首批协议支持范围与显式不支持边界

| 协议 Adapter | 已支持范围 | 明确报 `ProviderUnsupportedError` 的场景 |
| --- | --- | --- |
| `OpenAIChatCompletionsAdapter` (`openai.chat_completions`) | 普通/流式；`instructions`、同轮 `LLMReasoning` + `LLMMessage(assistant)` + 多 `LLMToolCall` 分组（连续独立 assistant 消息独立成条）；原始未解析工具 `arguments` 与扩展字段；`URLSource`/`DataSource` 图片、`DataSource` 音频、`DataSource`/`ProviderSource` 文件；`json_object`/`json_schema`（`strict=True` 自动补 `additionalProperties: false`）、`reasoning.effort`、`modalities`/`audio`（动态 `mime_type` 与安全 Base64 聚合）；`Usage`、`annotations`、拒答与截断、同连接 `LLMProviderItem` | 多候选响应/流（`len(choices) > 1` 或 `index != 0`）、未解析 `AssetSource`、`VideoContent`、多模态 `LLMToolResult`、`reasoning.budget_tokens`、`reasoning.enabled=False`、无 `effort` 的 `reasoning.enabled=True`、`image` 输出模态、匿名/跨连接 `ProviderSource` 或 `LLMNativeData`、无明文的加密/签名/隐藏 `LLMReasoning` |
| `OpenAIResponsesAdapter` (`openai.responses`) | 普通/流式；顶层 `instructions`；平铺输入/输出（`message`、`function_call`、`function_call_output` 含多模态、`reasoning` 含 `summary` 与 `encrypted_content`、hosted `LLMProviderItem`、未知 message 内容块保留）及同连接无损 `LLMNativeData` 回放；`URLSource`/`DataSource`/`ProviderSource` 图片与文件；`json_object`/`json_schema`（`strict=True` 自动补 `additionalProperties: false`）、`reasoning.effort`；`Usage`、拒答、`incomplete` 截断、`failed` 错误；流式优先解码权威终态并校验终态 `status` 一致性 | 非终态 `queued`/`in_progress`、未解析 `AssetSource`、`stop_sequences`、`reasoning.budget_tokens`、`reasoning.enabled=False`、无 `effort` 的 `reasoning.enabled=True`、非文本 `output_options`、`AudioContent`/`VideoContent` 输入、匿名/跨连接/跨协议 `LLMProviderItem`/`LLMNativeData`/`ProviderSource`/`encrypted_content`、签名推理 |
| `OpenAIEmbeddingsAdapter` (`openai.embeddings`) | 普通调用；单条 `str`、纯文本 `EmbeddingItem` 与批量混合输入；`dimensions`、`encoding_format`、`user`、`provider_options`；浮点向量与 Base64 字符串向量、`Usage` | 含非文本内容的多模态 `EmbeddingItem`、`task_type` |

## 4. 实际验证结果

验证环境：Ubuntu Linux x86_64（kernel `7.0.0-44-generic`），`CPython 3.12.16`，`uv 0.13.12`，`httpx 0.29.0`，`pydantic 2.14.4`，`pytest 9.2.0`，`ruff 0.17.6`。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（20 个包均已同步，无锁文件变动） |
| Agent 单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（**67 passed**：14 models + 53 providers） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（**67 passed**） |
| 全量工作区测试 | `uv run pytest` | 通过（**396 passed**：67 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | 通过（All checks passed） |
| 代码格式检查（Agent 源码、测试与报告） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/docs/reports` | 通过（28 files already formatted） |
| 代码格式检查（Agent 整包目录） | `uv run ruff format --check packages/autoagent-agent` | 未通过：仅报既有只读评审文档 `packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md:153`（其余 38 个文件全部通过） |
| 代码格式检查（全工作区） | `uv run ruff format --check .` | 未通过：仅报 3 处既有只读文档差异（上述 `PHASE1-REVIEW.md:153`，以及 `packages/autoagent-core/docs/DESIGN.md:232`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md:32`），其余 105 个文件通过 |
| 包构建 | `uv build --package autoagent-agent` | 通过（生成 `dist/autoagent_agent-0.1.0.tar.gz` 与 `dist/autoagent_agent-0.1.0-py3-none-any.whl`） |

## 5. Phase 1 Models 契约评估与未验证风险

- **Phase 1 Models 保持不变**：R1–R9 全部修复均在 `providers` 适配层内完成，未改动任何 Phase 1 Model。
- **未验证风险**：
  - 全部测试均基于 `httpx.MockTransport` 与离线 fixtures，未对真实 OpenAI 或第三方兼容服务端发起在线联调（建议后续验收前按需执行可选在线 smoke test）。
  - 当前仓库 `dev` 依赖未安装 `mypy` / `pyright`，未执行独立静态类型检查器。
  - R6 仅按确认口径补全 `type == "object"` 节点的 `additionalProperties: false`；对于包含 `default` 未列在 `required` 中的复杂 Pydantic 模型，不同版本 OpenAI strict 端点的具体校验规则仍建议在线 smoke test 验证。
- **验收状态**：本报告仅记录审查修复与验证事实，不构成 Phase 2 正式验收结论；提交供 Review Agent 复审及项目负责人确认。
