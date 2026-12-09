# Phase 2 实现与验证报告 — Provider 适配层（`providers`）

> 本报告记录按 [DESIGN.md](../DESIGN.md) §5、[PHASE2.md](../requirements/PHASE2.md)、[DECISIONS.md](../DECISIONS.md)、[第一轮实现审查及确认口径](../reviews/PHASE2-IMPLEMENTATION-REVIEW.md)（R1–R9）、[第二轮实现审查与精简要求](../reviews/PHASE2-IMPLEMENTATION-REVIEW-2.md)（R10–R14 与 §3/§4）以及最终收尾要求（R15–R18 修复、2.1–2.6 针对性精简与 R19–R20 边界记录）完成 `autoagent.agent.providers` 交付与验证的实际结果。

## 1. 交付摘要

在 `packages/autoagent-agent/src/autoagent/agent/providers/` 下完成了基于原生 `httpx` 的 Provider 适配层、全部审查修复（R1–R18 与 §3）以及针对性代码精简。全程未修改 Phase 1 Models、`src/autoagent/agent/__init__.py`、`packages/autoagent-core/` 或任何设计/决策/需求/评审/路线图文档：

- **依赖状态**：`packages/autoagent-agent/pyproject.toml` 仅新增运行时依赖 `httpx>=0.28,<1`（锁定 `httpx==0.29.0`），未引入任何厂商 SDK 或 `jsonschema`。
- **源码模块（9 个文件，共 3291 行）**：`__init__.py`、`base.py`、`errors.py`、`sse.py`、`http.py`、`_openai_common.py`、`openai_chat.py`、`openai_responses.py`、`openai_embeddings.py`。
- **离线测试（5 个 Provider 测试文件，59 项 Provider 用例；本包共 73 项用例）**：
  - `tests/test_providers_sse.py`（2 项）
  - `tests/test_providers_openai_chat.py`（15 项）
  - `tests/test_providers_openai_responses.py`（13 项）
  - `tests/test_providers_embeddings_lifecycle_and_errors.py`（6 项）
  - `tests/test_providers_review_regressions.py`（23 项，完整覆盖 R1–R18 与 §3 全部回归场景）

## 2. 本轮修复记录（R15–R18）

| 审查项 | 修复内容 | 回归测试 |
| --- | --- | --- |
| **R15**（显式 `native` 推理字段映射） | `openai_chat.py` 保留匿名 Provider 普通明文 `LLMReasoning(text=...)`（`native=None`）自动编码为 `reasoning_content` 的多轮回放能力；同时在编码含显式 `LLMNativeData` 的 `LLMReasoning` 时恢复 `reasoning` 与 `reasoning_content` 字段名识别与校验 | `test_r10_r15_reasoning_anonymous_replay_and_explicit_native_field` |
| **R16**（重复 `finish_reason` 后的生成拦截） | `openai_chat.py` 在处理当前 SSE 事件前先记录 `already_finished = finish_reason_raw is not None`，随后对任何在终态之后携带生成增量（`content`/`reasoning`/`tool_calls` 等）的事件均抛 `ProviderProtocolError`（即使该事件重复携带相同的 `finish_reason`）；合法晚到 Usage（`choices=[]`）与空 delta `{}` 继续允许 | `test_r16_chat_rejects_generation_after_finish_reason`（参数化覆盖 `None` 与 `"stop"`）、`test_r16_and_section3_valid_post_finish_model_fallback_audio_and_bad_status` |
| **R17**（移除未知字段递归拼接） | 删除 `_merge_delta_mapping`，不再对任意未知字符串字段做递归拼接；流式 `tool_calls` 仅对有明确增量语义的 `function.name`、`function.arguments` 与 `custom.input` 进行累积，其他未知字段按最新值覆写 | `test_r11_r12_r17_streaming_tool_calls_keys_custom_and_unknown_fields` |
| **R18**（具名连接解码保留 `reasoning` / `reasoning_content` 原生字段） | `openai_chat.py` 在 `parse_stream` 跟踪实际流式推理字段名（`reasoning_content` 或 `reasoning`），并在 `_decode_message_items` 中对已配置 `provider_id` 的连接生成 `LLMNativeData(provider_id=provider_id, protocol="openai.chat_completions", payload={field_name: raw_reasoning})`，确保普通与流式响应在下一轮同连接回放时使用正确原字段；匿名连接（`provider_id=None`）继续保持 `native=None` 的明文回放行为 | `test_r18_named_connection_preserves_reasoning_field_on_sync_and_stream_replay`（参数化覆盖 `reasoning` 与 `reasoning_content` 的普通/流式解码→同连接回放及匿名流式回放） |

> 前序 R1–R14 与 §3 修复（Chat 多候选拒绝、非终态拒绝、`reasoning.enabled`、动态音频 MIME 与含 padding Base64 拼接、匿名连接保护、`strict=True` 补 `additionalProperties: false`、Responses 未知消息整条保留与回放、Chat 连续独立 assistant 分组、Header 大小写合并与凭证脱敏/条件截断 `__cause__`、Chat 流式/非流式一致性、非连续 `tool_call` `item_key`、非 `function` 工具调用保留、有效 `model` 回退、未知音频格式回退 `application/octet-stream`、Responses 非字符串 `status` 归一化及默认 `timeout=None`）全部保留并持续由回归测试覆盖。

## 3. 针对性代码精简与保留复杂度说明

### 3.1 各阶段模块规模对比（行数）

| 模块 | 初版 (`56c7012`) | 一轮修复 (`33e29a4`) | 二轮精简 (`baeee39`) | 本轮精简后 | 较 `baeee39` 变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `base.py` | 155 | 155 | 155 | **169** | +14（新增单一 `collect_provider_options`） |
| `_openai_common.py` | 109 | 162 | 325 | **295** | -30（移除重复 `resolve_effective_option`） |
| `http.py` | 502 | 606 | 498 | **532** | +34（补泛型 `_JSONAdapter[ReqT, RespT]` 与统一 `raise_for_status`，见下说明） |
| `openai_chat.py` | 957 | 1291 | 1145 | **1124** | -21（含 R18 修复；较 `33e29a4` 累计 -167） |
| `openai_responses.py` | 837 | 968 | 760 | **751** | -9（较 `33e29a4` 累计 -217） |
| `openai_embeddings.py` | 219 | 219 | 185 | **190** | +5 |
| `sse.py` | 154 | 154 | 120 | **120** | 0 |
| `errors.py` / `__init__.py` | 110 | 110 | 110 | **110** | 0 |
| **Provider 源码合计** | **3043** | **3665** | **3298** | **3291** | **-7（较 `33e29a4` 累计 -374）** |

### 3.2 实际清理的逻辑（对照 2.1–2.6）

- **2.1 统一 Provider Options 解析**：在 `base.py` 提取单一纯函数 `collect_provider_options(...)`，`merge_provider_options` 直接复用它；删除 `_openai_common.py` 中重复的 `resolve_effective_option`，Chat/Responses/Embeddings 解析响应缺失 `model` 与 Chat 音频配置时均复用同一份 `overrides` 字典，无额外类或模型。
- **2.2 简化 Chat 流式 ToolCall 累积**：移除 `_merge_delta_mapping`、`_finalize_stream_tool_call` 及 `fn_name`/`fn_args`/`fn_extra`/`extra` 多层中间结构，改由 `tc_entries` 直接维护接近最终 wire 格式的字典，仅用 `tc_buffers` 缓冲增量字符串（`function.arguments`、`custom.input`）。
- **2.3 简化 Chat 最终响应构建**：将 11 参数的 `_build_response` 精简为纯函数 `_decode_message_items(...)` 并移除仅用于弥合两条路径差异的 `allow_empty_text` 特殊分支；普通与流式解码各自直接组装 `LLMResponse`。
- **2.4 清理 HTTP 层重复逻辑**：`_HTTPConnection` 统一提供 `raise_for_status`（覆盖普通与流式 HTTP >= 400 读取与脱敏）、`raise_transport_error -> NoReturn` 与 `protocol_error`；`_iter_sse` 直接驱动 `SSEParser` 消除嵌套的 `_raw_bytes()`/`iter_sse_events()` 多层异步生成器；新增轻量结构协议 `_ErrorAdapter` / `_JSONAdapter[ReqT, RespT]` 使 `send_json[ReqT, RespT]` 保留静态类型信息（`http.py` 因此增加 34 行类型声明，但运行时控制流与错误路径更统一、更少嵌套）。
- **2.5 清理协议映射中的过度防御**：移除 Chat/Responses 中针对封闭 Phase 1 联合类型（`LLMContent`、`LLMSource`、`LLMTextOutputFormat`）的不可达兜底分支，以及 `LLMToolResult` / `EmbeddingItem` 编码中的二次遍历；保留对外部不可信 Response/SSE 的全部协议与终态检查。
- **2.6 精简测试结构**：在 `test_providers_review_regressions.py` 提取 `_req`、`_chat_resp`、`_chat_chunk`、`_tc_delta`、`_sse`、`_mock_client`、`_collect_stream` 7 个轻量辅助函数，消除大量手写转义 JSON 字符串，对 R16 等同逻辑用例采用参数化，并合并 R7/R13、R8/R14、R10/R15、R11/R12/R17 关联场景（新增 R15–R17 覆盖且未弱化任何原有断言）。

### 3.3 保留的必要复杂度说明

- **外部 wire 边界校验**：所有来自 HTTP/SSE 的 JSON 结构、终态状态、多候选拒绝、`tool_calls` 索引/类型/`call_id` 冲突检查均属不可信外部输入边界，必须保留。
- **Chat 增量流状态聚合与 Base64 帧拼接**：Chat Completions 无服务端权威终态响应，且需处理非连续工具索引、`custom` 工具、晚到 Usage 与含 padding 独立 Base64 音频帧，属协议固有复杂度。
- **两类 HTTP Provider 平铺接口**：按既定架构保持 `HTTPLLMProvider` 与 `HTTPEmbeddingProvider` 独立平铺，不引入公共基类继承树。

## 4. 实际验证结果

验证环境：Ubuntu Linux x86_64（kernel `7.0.0-44-generic`），`CPython 3.12.16`，`uv 0.13.12`，`httpx 0.29.0`，`pydantic 2.14.4`，`pytest 9.2.0`，`ruff 0.17.6`。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（20 个包已同步，无锁文件变动） |
| Agent 单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（**73 passed**：14 models + 59 providers） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（**73 passed**） |
| 全量工作区测试 | `uv run pytest` | 通过（**402 passed**：73 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | 通过（All checks passed） |
| 代码格式检查（Agent 源码、测试与报告） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/docs/reports` | 通过（28 files already formatted） |
| 代码格式检查（Agent 整包目录） | `uv run ruff format --check packages/autoagent-agent` | 未通过：仅报既有只读评审文档 `packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md:153`（其余 39 个文件全部通过） |
| 包构建 | `uv build --package autoagent-agent` | 通过（生成 `dist/autoagent_agent-0.1.0.tar.gz` 与 `dist/autoagent_agent-0.1.0-py3-none-any.whl`） |

## 5. 已知边界、未验证风险与验收状态

- **已知边界（经确认本阶段不处理）**：
  - **R19（未知流式协议扩展字段聚合）**：Chat 流式 `tool_calls` 仅对有明确协议语义的 `function.name`、`function.arguments` 与 `custom.input` 做增量累积；其他未知流式协议扩展字段采用最新值覆盖，不保证任意未知协议的无损聚合。
  - **R20（普通与流式空文本响应 Item 结构差异）**：Chat 非流式响应显式返回 `"content": ""` 且无工具调用/拒答/音频时会产出含 `TextContent(text="")` 的 `LLMMessage`；流式 SSE 若未收到非空文本增量则不会构造空文本 `LLMMessage`，两者在纯空文本场景下可能存在 Item 结构差异。
- **离线验证边界**：全部测试均基于 `httpx.MockTransport` 与离线 JSON/SSE fixtures，未对真实 OpenAI 或第三方兼容服务端发起在线联调。
- **静态类型检查**：当前仓库 `dev` 依赖未安装 `mypy` / `pyright`，未运行独立静态类型检查器（`send_json[ReqT, RespT]` 泛型注解仅经人工核对与 Python 3.12 运行时验证）。
- **凭证脱敏边界**：覆盖框架可识别的 `api_key`、连接/注入 Client/Adapter 常见认证 Header 与 `base_url` 内嵌密码；不对任意自定义 `httpx.Auth` 内部状态作保证。
- **验收状态**：本报告仅记录 R15–R18 修复、已知边界（R19–R20）与实际验证结果，不构成 Phase 2 正式验收结论；提交供 Review Agent 复审及项目负责人确认。
