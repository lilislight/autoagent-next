# Phase 2.3 实现与验证报告 — 标准 Responses Adapter（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 2.3 标准 `ResponsesAdapter` 实现、原生 `output_text.annotations` 回放审查修复及真实 `autoagent-core` 集成验证，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`03e464d` → 初轮实现 `dba7ccf` → 本轮审查修复（`output_text` 回放补全标准 `annotations` 字段）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §5.10、[DECISIONS.md](../DECISIONS.md) AD-003、[PHASE2.3.md](../requirements/PHASE2.3.md)。

---

## 1. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §5.10 与 [PHASE2.3.md](../requirements/PHASE2.3.md)，新增 `providers/adapters/responses.py` 并在 `providers/adapters/__init__.py` 公开 `ResponsesAdapter`，未修改已验收的 Phase 1 Models、Phase 2.1 Provider 基础设施、Phase 2.2 `ChatCompletionsAdapter`、`packages/autoagent-core/`、`pyproject.toml`、`uv.lock` 或任何只读文档；未新增公共基类、兼容框架或第三方依赖。

### 1.1 源码变更（2 个文件）

| 文件 | 行数 | 职责与公开契约 |
| --- | ---: | --- |
| `src/autoagent/agent/providers/adapters/__init__.py` | 6 | 公开导出 `ChatCompletionsAdapter` 与 `ResponsesAdapter` |
| `src/autoagent/agent/providers/adapters/responses.py` | 549 | 实现 `ResponsesAdapter(path="responses")` 及 `build_request`、`parse_response`、`parse_stream` 三个标准 `LLMAdapter` 方法 |

### 1.2 实现的标准协议子集与边界

- **Request 编码**：
  - 标准 POST 请求（默认相对路径 `responses`，支持显式配置），直接映射 `model`、`input`、`instructions`、`tools`（平铺 `function` 结构，显式 `"strict": False`）、`temperature`、`top_p`、`max_output_tokens`、`text.format`（`type="json_schema"`、`name="response"`、`schema` 原样传递，不自动 `strict`、不改写 Schema、不修改输入 DTO）。
  - `None` 可选字段与空 `tools` 省略；不自动注入 `store`、`include`、`reasoning`、`previous_response_id` 或 `conversation`。
  - `provider_options` 浅层覆盖；已被原生 `input`/`tools`/`text` 覆盖的字段跳过对应统一编码；`stream` 最终由调用方法（`ainvoke`/`astream`）决定。
- **有序 Item 编解码与标准 Reasoning 回放**：
  - 严格保持输入输出列表原始顺序，不做相邻消息或工具调用合并。
  - `LLMMessage`：普通 `system`/`developer`/`user` 编码为 `input_text` 与 user `input_image`（data URL，`detail="auto"`）；手工构造的 `assistant` 使用简洁消息且不虚构 `id`；来自 Responses 解码的 `assistant` 输出消息在回传时保留 `id`/`status`/`phase` 并使用 `output_text`/`refusal` 结构，且始终以 DTO 当前 `text` 为权威。
  - `LLMToolCall` ↔ `function_call`：保留原始未解析 `arguments` 字符串，按需在 `native` 保留 `id`/`status` 并严格区分 `call_id` 与原生 item `id`，DTO 的 `call_id`/`name`/`arguments` 为权威；`LLMToolResult` ↔ `function_call_output`（`call_id` + 文本 `output`）。
  - `LLMReasoning` ↔ `reasoning`：解码时将可见 `summary` 文本映射为 `text`（空则 `None`），并在 `native` 保存 `{"protocol": "openai.responses", "data": 原始完整 reasoning item}`（深拷贝保留 `id`、`summary`、`encrypted_content` 等）；回传时按原样深拷贝透传 `data`，不伪造加密数据或 ID；缺少 `openai.responses` 原生数据的 `LLMReasoning` 显式报 `ProviderProtocolError`（可通过 `provider_options["input"]` 覆盖）。
- **Response 状态、Usage 与 Streaming 终态权威**：
  - `status="completed"`：含 `LLMToolCall` 时 `finish_reason="tool_calls"`，否则 `"stop"`；`status="incomplete"` 保留部分输出并映射 `max_output_tokens → "length"`、`content_filter → "content_filter"`、其他原因原值、缺失则 `"incomplete"`（不当作工具调用终态）。
  - `failed`/`cancelled` 或远端 `error` 抛出安全说明的 `ProviderAPIError`；`queued`/`in_progress` 等非终态或结构损坏抛出 `ProviderProtocolError`。
  - 标准 Usage 直接映射 `input_tokens`、`output_tokens`、`total_tokens`、`input_tokens_details.cached_tokens → cache_read_tokens`、`output_tokens_details.reasoning_tokens → reasoning_tokens`，缺失保持 `None`；`response.native` 保留 `id`、`status`、`incomplete_details` 与原始 `usage`。
  - `parse_stream` 仅持单次局部状态，映射 `response.output_text.delta`、`response.refusal.delta`、`response.function_call_arguments.delta`、`response.reasoning_summary_text.delta`、`response.reasoning_text.delta` 为对应 `LLMStreamDelta`（`item_key` 对齐 `item_id`，保留 `content_index`/`summary_index`），并在 `response.output_item.done` 产出 `LLMStreamItem`；最终以 `response.completed` / `response.incomplete` 的完整 `response` 对象直接复用 `parse_response` 作为权威结果，补发终态前尚未发出的 `LLMStreamItem` 且不重复发已发项，唯一 `LLMStreamCompleted` 后结束，不要求 `[DONE]`；忽略不影响结果的辅助事件（如 `output_item.added`）。
- **明确不支持的范围**：音视频内容、非 user 图片、非文本 `LLMToolResult`、Hosted/Custom Tools（如 `web_search_call`）及其他未支持输出 Item 均显式报 `ProviderProtocolError`。

### 1.3 审查修复记录（基于 `dba7ccf`）

- **`output_text` 回放补全 `annotations`**：`_encode_message()` 重新编码原生 Assistant Message 的 `output_text` 块时，此前缺少官方 Responses 协议要求的 `annotations` 字段。现对普通 `output_text` 固定补全 `"annotations": []`；同时在 `_decode_output_item()` 中若服务端返回非空 `annotations` 列表，利用现有 `TextContent.native`（`{"protocol": "openai.responses", "annotations": [...]}`）深拷贝保留并在回放时原样输出，不新增 Annotation Model 或通用回放框架。

---

## 2. 验证覆盖与 Core 集成证据（全部为离线 Mock / Fixtures）

> 说明：本轮所有验证均使用标准 Responses API JSON/SSE fixtures 与 `httpx.MockTransport` 离线执行，**未执行**真实远端 OpenAI API Key 联调。

1. **Adapter 单元测试（`packages/autoagent-agent/tests/test_adapter_responses.py`，5 项用例）**：
   - 标准 Request/Response 编解码（默认与自定义 `path`、`instructions`、角色、user `input_image`、平铺 function tool `strict=False`、原样 `text.format` JSON Schema、输入不可变、`provider_options` 覆盖与跳过编码、`stream` 方法决定、Usage 映射与缺省 `model` 回退）。
   - 有序 Item 与加密 Reasoning 往返（`[reasoning(empty summary + encrypted_content), message(普通 output_text 含 annotations=[] + 带 url_citation annotations 的 output_text + refusal + id/status/phase), function_call_1, function_call_2]` 解码顺序、`call_id` 与 `id` 分离、未解析原始 JSON 参数及 Turn 2 完整原样回放）。
   - Streaming 增量、去重补发与终态权威（覆盖推理/文本/拒答/工具参数增量、`output_item.added` 忽略、`output_item.done` 部分 reasoning 被最终 `response.completed` 完整 `encrypted_content` 与 Usage 覆盖、缺失 `output_item.done` 的 `fc_1` 自动补发一次、不依赖 `[DONE]`、与 `parse_response` 严格一致）。
   - 终态与错误边界（4 种 `incomplete` 原因保留部分输出且不视为 `tool_calls`、`failed`/`cancelled`/`queued`/`in_progress`、不支持输入与 `web_search_call`、流式 `response.incomplete`/`response.failed`/`error` 安全防泄露、畸形 JSON 及无终态 EOF）。
   - 共享 Adapter 与共享 Client 下的并发 `ainvoke` + `astream` 无状态串扰。
2. **真实 Core Workflow 跨包集成测试（`tests/test_responses_core_integration.py`）**：
   - 在真实 `Workflow`、`Invocation`、`Operator`、`Condition`、`Stream`、`StreamReducer` 中使用 `HTTPLLMProvider(ResponsesAdapter(), client=...)`，使用 `store=False` 与 `include=["reasoning.encrypted_content"]` 跑通**普通与流式两种模式**的两轮工具调用，断言 Turn 2 实际发出的 HTTP 请求体按原顺序完整回放了 `reasoning`（含 `encrypted_content` 与空 `summary`）、`function_call`（保留独立 `id` 与 `call_id`）及 `function_call_output`，并最终解析 `WeatherResult`。
3. **可直接运行的离线 Example（`packages/autoagent-agent/examples/responses_core_workflow.py`）**：
   - 在真实 Core Workflow 中离线演示带无状态加密 Reasoning 回放的两轮工具调用及 SSE 流式归约调用。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 无依赖与 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（31 passed, 0 warnings） | Phase 1 (9) + Phase 2.1 (10) + Phase 2.2 (7) + Phase 2.3 (5) |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（31 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（713 passed, 0 warnings） | 31 项 agent + 6 项根 `tests/` Core 集成 + 676 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（31 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 4 个示例 | 全部通过（exit 0, 0 warnings） | `core_models_workflow.py`、`http_provider_core_workflow.py`、`chat_completions_core_workflow.py`、`responses_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制与未验证事项

1. **仅覆盖标准 Responses 必要子集**：不实现 Hosted/Custom Tools（如 `web_search`、`file_search`、`code_interpreter`、`mcp`）、图片生成、音视频、非文本工具结果、后台轮询、服务端会话管理（`previous_response_id`/`conversation` 需调用方经 `provider_options` 自行传递）及跨协议历史转换。
2. **Reasoning 回放边界**：仅支持回放带有 `native={"protocol": "openai.responses", "data": ...}` 的标准 Responses `LLMReasoning`；手工构造或来自其他协议的 `LLMReasoning` 不会伪造为 Responses reasoning item，而是显式报 `ProviderProtocolError`（如需自定义可直接覆盖 `provider_options["input"]`）。
3. **未验证事项**：
   - 未执行真实远端 OpenAI API Key 联调（全部为离线标准协议 fixture 与 `httpx.MockTransport` 验证），不宣称对未实测的特定模型或兼容服务全量兼容。
   - 仓库未配置独立静态类型检查器（`mypy`/`pyright`），未运行独立静态类型检查。
4. **验收状态**：本报告仅记录实际实现与验证结果，不代表 Phase 2.3 已验收；提交至 `agent-rebuild` 分支供评审及项目负责人确认。
