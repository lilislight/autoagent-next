# Phase 2.2 实现与验证报告 — 标准 Chat Completions Adapter（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 2.2 标准 `ChatCompletionsAdapter` 实现、流式跨 Chunk 多 Choice 审查修复及真实 `autoagent-core` 集成验证，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`8069803` → 初轮实现 `a47b093` → 本轮审查修复（流式跨 Chunk `choice.index` 多 Choice 拒绝）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §5.9、[DECISIONS.md](../DECISIONS.md) AD-003、[PHASE2.2.md](../requirements/PHASE2.2.md)。

---

## 1. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §5.9 与 [PHASE2.2.md](../requirements/PHASE2.2.md)，仅新增 `providers/adapters/` 目录与标准 `ChatCompletionsAdapter`，未修改已验收的 Phase 1 Models、Phase 2.1 Provider 基础设施、`packages/autoagent-core/`、`pyproject.toml`、`uv.lock` 或任何只读文档。

### 1.1 源码结构（2 个文件，合计 587 行）

| 文件 | 行数 | 职责与公开契约 |
| --- | ---: | --- |
| `src/autoagent/agent/providers/adapters/__init__.py` | 5 | 公开导出 `ChatCompletionsAdapter` |
| `src/autoagent/agent/providers/adapters/chat_completions.py` | 582 | 实现 `ChatCompletionsAdapter(path="chat/completions")` 及 `build_request`、`parse_response`、`parse_stream` 三个标准 `LLMAdapter` 方法 |

### 1.2 实现的协议子集与边界

- **Request 编码**：
  - 标准 POST 请求（默认相对路径 `chat/completions`，支持显式配置），`model`、`messages`、`tools`（`type="function"`）、`temperature`、`top_p`、`max_completion_tokens`、`response_format`（`{"type": "json_schema", "json_schema": {"name": "response", "schema": ...}}`）与 `stream`。
  - `None` 可选字段和空 `tools` 不发送；工具参数 Schema 与 `output_schema` 原样透传，不启用 `strict`、不改写、不修改输入 DTO。
  - `instructions` 映射为前置 `system` message；支持 `system`/`developer`/`user`/`assistant` 角色及 user 文本 + 图片（`image_url` data URL）。
  - 流式请求默认发送 `stream_options: {"include_usage": True}` 与 `Accept: text/event-stream`；`provider_options` 浅层覆盖顶层 JSON 字段，已覆盖的 `messages`/`tools`/`response_format`/`stream_options` 跳过对应通用编码；`stream` 最终由调用方法（`ainvoke`/`astream`）决定。
- **顺序 Assistant 分组与多轮工具调用**：
  - 将同一轮次相邻的 Assistant `LLMMessage` 与 `LLMToolCall` 合并为一条 `assistant` message（仅工具调用时 `content=None`）；连续独立 Assistant Message 保持各自边界，不引入 `group_id` 或合成 ID；`LLMToolCall.arguments` 保留原始未解析字符串；`LLMToolResult` 映射为 `role="tool"` + `tool_call_id` + 文本 `content`，不编造非标准 `is_error` 字段。
- **Response 解码与 Streaming 聚合**：
  - 单 Choice 响应按「Assistant `LLMMessage`（有文本/拒答时）→ `LLMToolCall` 列表」顺序解码，复用同一 `_build_response` 与 `_parse_usage` 辅助函数保证普通与流式语义一致。
  - 保留原始 `finish_reason` 字符串，可见 `refusal` 文本作为普通 `TextContent` 并在 `response.native["refusal"]` 记录；`native` 仅保留必要元数据（`id`、原始 `usage`、`refusal`），不保存整份原始响应。
  - 映射标准 `LLMUsage`（`prompt_tokens`、`completion_tokens`、`total_tokens`、`completion_tokens_details.reasoning_tokens`、`prompt_tokens_details.cached_tokens`），缺失值保持 `None`。
  - `parse_stream` 使用局部状态按 `index` 累积多工具调用与文本/拒答增量，产出稳定 `item_key`（`"message"`、`"tool_call_<index>"`）的 `LLMStreamDelta`、最终 `LLMStreamItem` 及唯一 `LLMStreamCompleted`；支持末尾 `choices: []` 的 usage-only chunk，并要求存在 `finish_reason` 与 `[DONE]` 才视为完整成功流。
- **明确不支持的边界（不静默丢弃、不假装支持）**：
  - `LLMReasoning` 输入、音视频内容、非 user 图片、非文本 `LLMToolResult`、多 Choice 响应（含单 Chunk 多元素与跨 SSE Chunk 不同 `choice.index`）、非 `function` 类型工具调用及音频输出均显式抛出 `ProviderProtocolError`；流式远端错误（`event: error` 或 `{"error": ...}`）抛出安全说明的 `ProviderAPIError`，不透出原始错误正文。

### 1.3 审查修复记录（基于 `a47b093`）

- **流式跨 Chunk 多 Choice 识别**：`ChatCompletionsAdapter.parse_stream()` 此前仅检查 `len(choices) > 1`，无法拦截不同 `choice.index` 分别位于独立 SSE Chunk 中的多 Choice 响应。现校验每个流式 `choice` 的 `index`（缺省按 `0` 处理，拒绝非整数/布尔/负数及任何 `index != 0`），命中非零 `choice.index` 时立即抛出既有 `ProviderProtocolError("Chat Completions standard adapter does not support multiple choices")`，防止不同 Choice 内容被错误拼接。

---

## 2. 验证覆盖与 Core 集成证据（全部为离线 Mock / Fixtures）

> 说明：本轮所有验证均使用标准 Chat Completions JSON/SSE fixtures 与 `httpx.MockTransport` 离线完成，**未执行**真实远端 OpenAI API Key 联调。

1. **Adapter 单元测试（`packages/autoagent-agent/tests/test_adapter_chat_completions.py`，7 项用例）**：
   - 标准非流式请求与响应（`instructions`、`developer`/`user` 文本与图片 data URL、`max_completion_tokens`、省略可选空字段、完整/缺失 `LLMUsage`、响应 `model` 缺省回退有效请求 `model`）。
   - `provider_options` 覆盖与原样 Schema 透传（验证不修改输入 Schema、不默认加 `strict`，覆盖 `messages`/`tools`/`response_format`/`stream_options` 时跳过对应统一编码，且 `stream` 始终由调用方法决定）。
   - 多轮多工具调用与边界（单轮返回 2 个工具调用含非法原始 JSON 参数、回传关联 `tool_call_id`、无文本工具组 `content=None`、连续独立 Assistant Message 保持独立边界）。
   - 流式交叉多工具增量聚合、末尾 usage-only chunk、稳定 `item_key`、唯一 `LLMStreamCompleted`、与普通响应严格等价以及拒答/截断正常返回。
   - 外部错误与不支持范围（畸形 JSON、缺失 `[DONE]`、缺失 `finish_reason`、单 Chunk 多 Choice、远端流 error 不泄漏原文、不支持的输入/输出类型）。
   - 流式跨 Chunk 不同 `choice.index` 回归（`test_streaming_separate_choice_indices_rejected`：覆盖 `index=0` 后到达 `index=1` 及首个 Chunk 即 `index=1` 两种场景，均抛出 `ProviderProtocolError`）。
   - 共享 Adapter 与共享 Client 下的并发 `ainvoke` + `astream` 状态隔离。
2. **真实 Core Workflow 跨包集成测试（`tests/test_chat_completions_core_integration.py`）**：
   - 通过真实 `Workflow`、`Invocation`、`Operator`、`Condition`、`Stream` 与 `StreamReducer`，直接使用 `HTTPLLMProvider(ChatCompletionsAdapter(), client=...)` 完成**普通与流式两种模式**的两轮多工具调用（Turn 1 返回 2 个并行工具调用 → 模拟工具节点执行并构造 Turn 2 `LLMRequest` → Turn 2 解析 `CityReport` 结构化输出并保留末尾 Usage），断言 Turn 2 发出的 `messages` 精确分组为 `["system", "user", "assistant", "tool", "tool"]` 且包含 2 个 `tool_calls`。
3. **可直接运行的离线 Example（`packages/autoagent-agent/examples/chat_completions_core_workflow.py`）**：
   - 在真实 Core Workflow 中离线演示标准多轮工具调用（`get_weather` → 回传结果 → 最终回答与 token 统计）及 SSE 流式归约调用。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 无依赖与 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（26 passed, 0 warnings） | Phase 1 (9) + Phase 2.1 (10) + Phase 2.2 (7) |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（26 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（707 passed, 0 warnings） | 26 项 agent + 5 项根 `tests/` Core 集成 + 676 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（27 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 3 个示例 | 全部通过（exit 0, 0 warnings） | `core_models_workflow.py`、`http_provider_core_workflow.py`、`chat_completions_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制与未验证事项

1. **仅实现标准 Chat Completions 必要子集**：不包含 DeepSeek/Gemini 等兼容扩展（如 `reasoning_content` / Thought Signature）、非标准 Reasoning、加密推理回放、音视频输入输出、多 Choice、Hosted/Custom Tools、Responses API 或 Embedding Provider；不宣称对未实测的特定模型或兼容网关全量兼容。
2. **参数与 Schema 不做自动改写**：`max_output_tokens` 固定映射为标准 `max_completion_tokens`；需 `max_tokens` 或 `strict: true` 的服务需由调用方经 `provider_options` 显式传入。
3. **未验证事项**：
   - 未执行真实远端 API Key 联调（全部为离线标准协议 fixture 与 `httpx.MockTransport` 验证）。
   - 仓库未配置独立静态类型检查器（`mypy`/`pyright`），未运行独立静态类型检查。
4. **验收状态**：本报告仅记录实际实现与验证结果，不代表 Phase 2.2 已验收；提交至 `agent-rebuild` 分支供评审及项目负责人确认。
