# Phase 2 实现与验证报告 — Provider 适配层（`providers`）

> 本报告记录按 [DESIGN.md](../DESIGN.md) §5、[PHASE2.md](../requirements/PHASE2.md) 与 [DECISIONS.md](../DECISIONS.md) 完成 `autoagent.agent.providers` 实现的交付内容、协议支持边界、实测验证结果与未验证风险。

## 1. 交付摘要

在 `packages/autoagent-agent/src/autoagent/agent/providers/` 下完成了基于原生 `httpx` 的轻量 Provider 适配层，未修改 Phase 1 Models、`src/autoagent/agent/__init__.py`、`packages/autoagent-core/` 或任何设计/决策/需求/评审/路线图文档：

- **依赖与锁文件**：
  - `packages/autoagent-agent/pyproject.toml` 新增运行时依赖 `httpx>=0.28,<1`（不引入 `openai`、`anthropic`、`litellm` 等厂商 SDK），已通过 `uv sync --all-packages` 更新 `uv.lock`（锁定 `httpx==0.29.0`）。
- **源码实现（`src/autoagent/agent/providers/`，共 9 个文件）**：
  - `errors.py`：轻量统一错误层次（`ProviderError`、`ProviderNetworkError`、`ProviderTimeoutError`、`ProviderAPIError`、`ProviderProtocolError`、`ProviderUnsupportedError`），保留 `provider_id`、`protocol`、`status_code`、`request_id`、`error_code`、`error_type`、`retryable` 及原始异常链。
  - `sse.py`：与厂商无关的增量 UTF-8 SSE 解析器（`SSEEvent`、`SSEParser`、`iter_sse_events`），处理任意分块、多字节 UTF-8、`\r\n`/`\r`/`\n`、BOM、多行 `data:`、`event`/`id`/`retry` 字段与注释心跳，不解析 JSON 或 `[DONE]`。
  - `base.py`：行为接口 `LLMProvider`、`EmbeddingProvider`，无状态协议适配器协议 `LLMAdapter`、`EmbeddingAdapter`，请求描述 `HTTPRequestSpec`（支持 `method`/`path`/`headers`/`query`/`json_body`），以及 `merge_provider_options` 公共合并逻辑。
  - `http.py`：`HTTPLLMProvider` 与 `HTTPEmbeddingProvider`，组合 `httpx.AsyncClient`（支持自建与外部注入，仅关闭自有 Client）与无状态 Adapter；单次 HTTP Response/Stream 在完成、失败、取消或显式关闭时可靠释放；不隐式重试，不吞没 `CancelledError` 或内部程序错误，对错误消息及 `repr` 屏蔽 `api_key`。
  - `_openai_common.py`：OpenAI 兼容错误解析及 `ProviderSource` / `LLMNativeData` 身份一致性校验辅助函数。
  - `openai_chat.py`：`OpenAIChatCompletionsAdapter`（`protocol="openai.chat_completions"`）。
  - `openai_responses.py`：`OpenAIResponsesAdapter`（`protocol="openai.responses"`）。
  - `openai_embeddings.py`：`OpenAIEmbeddingsAdapter`（`protocol="openai.embeddings"`）。
  - `__init__.py`：统一导出全部公开符号；`src/autoagent/agent/__init__.py` 保持仅导出 `__version__`。
- **离线单元测试（4 个新增测试文件，36 项新增用例；本包总计 50 项用例）**：
  - `tests/test_providers_sse.py`：SSE 单字节分块、多字节 UTF-8、CRLF/CR、注释、多行 `data` 与未终结尾部不误派发。
  - `tests/test_providers_openai_chat.py`：Chat Completions 普通/流式调用、同 Provider 多模型与 Adapter 跨连接复用、Options 优先级/浅层替换/原生覆盖/Request 不可变、4 种调用模式与 `stream` 覆盖、工具分组/推理/多模态/结构化输出/拒答/截断、显式不支持错误、流式累积/晚到 Usage/终态拒答/缺失终态与远端错误。
  - `tests/test_providers_openai_responses.py`：Responses 平铺有序输出、加密推理与 hosted `LLMProviderItem` 同协议无损回放、多模态与多模态工具结果、4 种调用模式、权威终态解码、流式拒答仅落终态、截断/失败/缺失终态与显式不支持错误。
  - `tests/test_providers_embeddings_lifecycle_and_errors.py`：Embeddings 单条/批量/浮点与 Base64 向量/Usage/Options/多模态显式失败、并发调用无状态污染、流在正常/异常/提前关闭/取消时的资源释放、自有与借用 Client 所有权、超时/网络/HTTP/协议错误分类与凭证脱敏、异常不误包以及子进程导入隔离检查。

## 2. 首批协议支持范围与显式不支持边界

| 协议 Adapter | 已支持范围 | 明确报 `ProviderUnsupportedError` 的场景 |
| --- | --- | --- |
| `OpenAIChatCompletionsAdapter` (`openai.chat_completions`) | 普通/流式；`instructions`、平铺项分组为 assistant 消息（支持 `reasoning_content` + 文本 + 多工具调用）；原始未解析工具 `arguments`；`URLSource`/`DataSource` 图片、`DataSource` 音频、`DataSource`/`ProviderSource` 文件；`json_object`/`json_schema`、`reasoning.effort`、`modalities`/`audio`；`Usage`（含缓存与推理 token）、拒答与截断、同协议 `LLMProviderItem` | 未解析 `AssetSource`、`VideoContent`、多模态 `LLMToolResult`、`reasoning.budget_tokens`、`image` 输出模态、跨连接 `ProviderSource`、跨协议/无明文的加密/签名/隐藏 `LLMReasoning` |
| `OpenAIResponsesAdapter` (`openai.responses`) | 普通/流式；顶层 `instructions`；平铺输入/输出（`message`、`function_call`、`function_call_output` 含多模态、`reasoning` 含 `summary` 与 `encrypted_content`、hosted `LLMProviderItem`）及同协议无损 `LLMNativeData` 回放；`URLSource`/`DataSource`/`ProviderSource` 图片与文件；`json_object`/`json_schema`、`reasoning.effort`；`Usage`、拒答、`incomplete` 截断、`failed` 错误；流式优先解码 `response.completed`/`response.incomplete` 权威终态 | 未解析 `AssetSource`、`stop_sequences`、`reasoning.budget_tokens`、非文本 `output_options`（`modalities`/`audio`/`image`）、`AudioContent`/`VideoContent` 输入、跨协议 `LLMProviderItem`/`LLMNativeData`/签名推理、跨连接 `ProviderSource` |
| `OpenAIEmbeddingsAdapter` (`openai.embeddings`) | 普通调用；单条 `str`、纯文本 `EmbeddingItem` 与批量混合输入；`dimensions`、`encoding_format`、`user`、`provider_options`；浮点向量与 Base64 字符串向量、`Usage` | 含非文本内容的多模态 `EmbeddingItem`、`task_type` |

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64（kernel `7.0.0-44-generic`），`CPython 3.12.16`，`uv 0.13.12`，`httpx 0.29.0`，`pydantic 2.14.4`，`pytest 9.2.0`，`ruff 0.17.6`。

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（更新 `uv.lock`，安装 `httpx 0.29.0`） |
| Agent 单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（50 passed：14 models + 36 providers） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（50 passed） |
| 全量工作区测试 | `uv run pytest` | 通过（379 passed：50 agent + 329 core） |
| 代码 Lint | `uv run ruff check .` | 通过（All checks passed） |
| 代码格式检查（Agent 源码、测试与报告） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/docs/reports` | 通过 |
| 代码格式检查（Agent 整包目录） | `uv run ruff format --check packages/autoagent-agent` | 未通过：仅报既有只读评审文档 `packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md:153`（其余 35 个文件全部通过） |
| 代码格式检查（全工作区） | `uv run ruff format --check .` | 未通过：仅报 3 处既有只读文档差异（上述 `PHASE1-REVIEW.md:153`，以及 `packages/autoagent-core/docs/DESIGN.md:232`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md:32`），其余 102 个文件通过 |
| 包构建 | `uv build --package autoagent-agent` | 通过（生成 `dist/autoagent_agent-0.1.0.tar.gz` 与 `dist/autoagent_agent-0.1.0-py3-none-any.whl`） |

## 4. Phase 1 Models 契约评估、未验证风险与说明

- **Phase 1 Models 表达能力确认**：通过首批三个协议的离线 JSON/SSE fixture 验证，现有 Phase 1 Models 完整承载了文本、多工具调用、Chat 分组、Responses 平铺有序输出、加密推理与 hosted items 回放、多模态来源、终态拒答、截断、Usage 与 Embedding 浮点/Base64 表示，**本阶段无需修改 Phase 1 Models**。
- **已确认但不属于本阶段修正范围的观察**：
  - Chat Completions 兼容生态中不同厂商对推理字段（如 `reasoning_content` / `reasoning`）及 `max_completion_tokens` vs 旧字段 `max_tokens` 存在差异；当前实现按 OpenAI 现行规范映射公共字段，并保留 `provider_options` 原生 body 覆盖能力供特定网关显式调整。
  - 上述 3 处 `ruff format --check` 差异均位于 Coding Agent 无权修改的既有只读文档（`docs/reviews/` 与 `autoagent-core/docs/`），本次未改动。
- **未验证风险**：
  - 全部测试均基于 `httpx.MockTransport` 与离线 fixtures，未对真实 OpenAI 或第三方兼容服务端发起在线联调。
  - 当前仓库 `dev` 依赖未安装 `mypy` / `pyright`，未执行独立静态类型检查器。
- **验收状态**：本报告仅记录实现与验证事实，不构成 Phase 2 正式验收结论；提交供 Review Agent 评审及项目负责人确认。
