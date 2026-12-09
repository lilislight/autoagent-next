# Phase 2 实现与验证报告 — Provider 适配层（`providers`）

> 本报告记录按 [DESIGN.md](../DESIGN.md) §5、[PHASE2.md](../requirements/PHASE2.md)、[DECISIONS.md](../DECISIONS.md)、[第一轮实现审查及确认口径](../reviews/PHASE2-IMPLEMENTATION-REVIEW.md)（R1–R9）以及 [第二轮实现审查与精简要求](../reviews/PHASE2-IMPLEMENTATION-REVIEW-2.md)（R10–R14、§3 局部问题与 §4 代码精简）完成 `autoagent.agent.providers` 修复、精简与验证的实际结果。

## 1. 交付摘要

在 `packages/autoagent-agent/src/autoagent/agent/providers/` 下完成了基于原生 `httpx` 的 Provider 适配层、两轮审查修复（R1–R14 与 §3 局部问题）以及针对性的代码去重与精简。全程未修改 Phase 1 Models、`src/autoagent/agent/__init__.py`、`packages/autoagent-core/` 或任何设计/决策/需求/评审/路线图文档：

- **依赖状态**：`packages/autoagent-agent/pyproject.toml` 声明运行时依赖 `httpx>=0.28,<1`（锁定 `httpx==0.29.0`），未引入任何厂商 SDK 或 `jsonschema`。
- **源码模块（9 个文件，共 3298 行，较上轮精简 364 行）**：`__init__.py`、`base.py`、`errors.py`、`sse.py`、`http.py`、`_openai_common.py`、`openai_chat.py`、`openai_responses.py`、`openai_embeddings.py`。
- **离线测试（5 个 Provider 测试文件，58 项 Provider 用例；本包共 72 项用例）**：
  - `tests/test_providers_sse.py`（2 项）
  - `tests/test_providers_openai_chat.py`（15 项）
  - `tests/test_providers_openai_responses.py`（13 项）
  - `tests/test_providers_embeddings_lifecycle_and_errors.py`（6 项）
  - `tests/test_providers_review_regressions.py`（22 项，覆盖 R1–R14 与 §3 全部回归场景）

## 2. 本轮修复记录（R10–R14 与 §3 局部问题）

### 2.1 经负责人确认的语义变更与修复

| 项目 | 确认口径与实现 | 回归测试 |
| --- | --- | --- |
| **R10**（匿名明文推理回放） | Chat 解码普通明文 `reasoning_content`/`reasoning` 不再生成连接专属 `LLMNativeData`（`native=None`），编码明文 `LLMReasoning` 默认映射为 `reasoning_content`，匿名 Provider（`provider_id=None`）可自然多轮回放；`ProviderSource`、`encrypted_content`、`LLMProviderItem`、带 `id` 音频引用及含扩展字段的 `native` 仍强制校验 `provider_id` | `test_r10_anonymous_chat_plaintext_reasoning_replays_naturally`、`test_r5_anonymous_connection_blocks_connection_scoped_replay` |
| **R13**（Responses 未知 `message.content`） | Responses `message.content` 全为已知块（`output_text`/`refusal`）时正常解码为 `LLMMessage`；只要含任意未知块，整条原始 `message` 以 `LLMProviderItem(provider_type="message", id=..., native=LLMNativeData(..., payload=dict(raw)))` 保留（同时提取其中 `refusal`），保持顺序完整且支持同连接完整无损回放 | `test_r7_r13_responses_preserves_unknown_message_intact_and_replays` |
| **R14**（凭证脱敏与异常链） | 将 Adapter 提供的 `spec.headers` 纳入已知认证 Header 脱敏范围；传输/超时异常默认保留 `raise ... from exc` 原始异常链，**仅当检测到 `str(exc)` 实际包含已知秘密时**使用 `from None` 截断原异常链，防止 traceback 泄漏凭证 | `test_r14_adapter_auth_header_redaction_and_cause_preservation`、`test_r8_case_insensitive_headers_and_credential_redaction` |
| **§3 音频未知格式** | 响应与实际发送配置（含 `provider_options` 覆盖）均未声明音频格式时，使用中性 `"application/octet-stream"`，不再无依据猜测 `"audio/wav"` | `test_section3_effective_model_fallback_audio_default_post_finish_and_bad_status` |

### 2.2 明确缺陷与局部正确性修复

| 项目 | 修复内容 | 回归测试 |
| --- | --- | --- |
| **R11**（流式 `tool_call` `item_key` 稳定性） | Chat 流式终态 `LLMStreamItem` 复用上游真实 `tool_call` `index` 作为 `item_key`（与 Delta 一致，允许非连续 index 如 0 与 2）；同一 `index` 出现不同非空 `call_id` 时抛 `ProviderProtocolError` | `test_r11_chat_streaming_tool_call_keys_and_conflicting_id` |
| **R12**（非 `function` 工具调用） | Chat 普通与流式均区分 `type == "function"` 与非 `function`（如 `custom`）工具调用；非 `function` 工具调用不伪装为本地 `LLMToolCall`，以 `LLMProviderItem(provider_type="tool_call.<type>", ...)` 保留并支持同连接回放至 `assistant.tool_calls` | `test_r12_chat_non_function_tool_calls_preserved_and_replayed` |
| **§3 有效 `model` 回退** | Chat、Responses、Embeddings 响应缺少 `model` 时，回退到应用 `provider_options` 合并后的实际发送 `model`（不再误用被覆盖前的 `request.model`） | `test_section3_effective_model_fallback_audio_default_post_finish_and_bad_status` |
| **§3 Chat `finish_reason` 后生成** | `finish_reason` 到达后继续允许合法晚到 Usage、`choices=[]`、空 delta 与 `[DONE]`；若后续事件继续发送生成类 delta（`content`/`reasoning`/`tool_calls` 等）或冲突的 `finish_reason`，抛 `ProviderProtocolError` | `test_section3_effective_model_fallback_audio_default_post_finish_and_bad_status` |
| **§3 Responses 非字符串 `status`** | 在集合成员判断前先检查 `isinstance(status, str)`，`list`/`dict` 等不可哈希异常载荷稳定归一为 `ProviderProtocolError` 而非 `TypeError` | `test_section3_effective_model_fallback_audio_default_post_finish_and_bad_status` |

> 第一轮 R1–R9 修复（Chat 多候选拒绝、非终态拒绝、`reasoning.enabled`、非 WAV 音频与含 padding 流式 Base64 拼接、匿名连接保护、`strict=True` 补 `additionalProperties: false`、Chat 连续独立 assistant 分组、大小写不敏感 Header 合并、Chat 流式/非流式一致性及默认 `timeout=None`）全部保留并持续由回归测试保护。

## 3. 代码精简前后对比与必要复杂度说明

### 3.1 模块规模对比（行数）

| 模块 | 初版 (`56c7012`) | 一轮修复 (`33e29a4`) | 本轮精简后 | 较上轮变化 |
| --- | ---: | ---: | ---: | ---: |
| `http.py` | 502 | 606 | **498** | -108 (-17.8%) |
| `openai_chat.py` | 957 | 1291 | **1145** | -146 (-11.3%) |
| `openai_responses.py` | 837 | 968 | **760** | -208 (-21.5%) |
| `openai_embeddings.py` | 219 | 219 | **185** | -34 (-15.5%) |
| `_openai_common.py` | 109 | 162 | **325** | +163（承接三适配器公共逻辑） |
| `sse.py` | 154 | 154 | **120** | -34 (-22.1%) |
| `base.py` / `errors.py` / `__init__.py` | 265 | 265 | **265** | 0 |
| **Provider 源码合计** | **3043** | **3665** | **3298** | **-367 (-10.0%)** |

### 3.2 实际消除/合并的重复逻辑

- **`http.py`**：提取私有组合辅助组件 `_HTTPConnection`，统一 `HTTPLLMProvider` 与 `HTTPEmbeddingProvider` 的 Client 初始化、所有权关闭、URL 拼接/脱敏、大小写不敏感 Header 构建、已知凭证收集（含 `spec.headers`）、传输异常包装（含条件截断 `__cause__`）及非流式 JSON 发送与错误解码流程；保留两类公开 Provider 接口独立、无多层继承。
- **`_openai_common.py` 合并三适配器共同语义**：抽取 `extract_reasoning_effort`、`resolve_effective_option`、`resolve_response_model`、`parse_sse_json`、`stream_headers`、`encode_tool_function`、`encode_json_schema_format`、`parse_llm_usage`，消除 Chat/Responses/Embeddings 之间重复的 Options 解析、工具/Schema 编码、SSE JSON 解析与 Usage 映射。
- **`openai_chat.py` / `openai_responses.py`**：引入局部 `_proto` / `_unsup` 错误构造辅助消除数十处重复参数传递；Responses 流式增量改为 `_DELTA_EVENT_MAP` 查表分派；移除 R13 原先拆分 `message.content.*` 产生的特殊回放拒绝逻辑；`sse.py` 改用标准 `\r\n|\r|\n` 正则按行切分，简化状态机同时严格遵守 SSE 换行规范。

### 3.3 保留的必要复杂度说明

- **外部 wire 边界校验**：对不可信的服务端 JSON/SSE 保留了必要的类型/终态/候选索引/`call_id` 冲突校验，确保畸形或残缺响应不会伪造成功 `LLMResponse` 或抛出未归一化 `TypeError`/`KeyError`。
- **Chat 流式状态机与 Base64 帧拼接**：Chat Completions 协议本身为纯增量流（无服务端权威终态），且需兼顾 `function` 与非 `function` 工具调用、非连续 `index`、晚到 Usage、独立含 padding Base64 音频帧与 `finish_reason` 后状态一致性，因此 `openai_chat.py` 的流式累积与共用终态构造属于协议固有复杂度。
- **两类 HTTP Provider 独立薄封装**：按已确认设计保持 `HTTPLLMProvider` 与 `HTTPEmbeddingProvider` 为平铺公开类、不引入 `BaseHTTPProvider` 继承树或独立 Transport 抽象。

## 4. 实际验证结果

验证环境：Ubuntu Linux x86_64（kernel `7.0.0-44-generic`），`CPython 3.12.16`，`uv 0.13.12`，`httpx 0.29.0`，`pydantic 2.14.4`，`pytest 9.2.0`，`ruff 0.17.6`。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（20 个包已同步，无锁文件变动） |
| Agent 单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（**72 passed**：14 models + 58 providers） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（**72 passed**） |
| 全量工作区测试 | `uv run pytest` | 通过（**401 passed**：72 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | 通过（All checks passed） |
| 代码格式检查（Agent 源码、测试与报告） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/docs/reports` | 通过（28 files already formatted） |
| 代码格式检查（Agent 整包目录） | `uv run ruff format --check packages/autoagent-agent` | 未通过：仅报既有只读评审文档 `packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md:153`（其余 39 个文件全部通过） |
| 包构建 | `uv build --package autoagent-agent` | 通过（生成 `dist/autoagent_agent-0.1.0.tar.gz` 与 `dist/autoagent_agent-0.1.0-py3-none-any.whl`） |

## 5. 未验证风险与验收状态

- **离线验证边界**：全部测试均基于 `httpx.MockTransport` 与离线 JSON/SSE fixtures，未对真实 OpenAI 或第三方兼容服务端发起在线联调（建议验收前按需执行可选在线 smoke test）。
- **静态类型检查**：当前仓库 `dev` 依赖未安装 `mypy` / `pyright`，未运行独立静态类型检查器。
- **凭证脱敏边界**：R14 脱敏覆盖框架可识别的 `api_key`、连接/注入 Client/Adapter 常见认证 Header 与 `base_url` 内嵌密码；不对任意自定义 `httpx.Auth` 内部私有状态或无边界业务响应扫描作保证。
- **验收状态**：本报告仅记录第二轮审查修复、精简与验证事实，不构成 Phase 2 正式验收结论；提交供 Review Agent 复审及项目负责人确认。
