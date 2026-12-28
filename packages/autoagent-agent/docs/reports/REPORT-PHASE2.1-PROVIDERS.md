# Phase 2.1 实现与验证报告 — Provider 基础设施（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 2.1 Provider 基础设施实现及真实 `autoagent-core` 集成验证，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`b667407`（基于已验收 Phase 1 提交 `07d49a0` / 验收 `59b9b5e`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §5、[DECISIONS.md](../DECISIONS.md) AD-002、[PHASE2.1.md](../requirements/PHASE2.1.md)。

---

## 1. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §5 与 [PHASE2.1.md](../requirements/PHASE2.1.md)，在 `packages/autoagent-agent/src/autoagent/agent/providers/` 下建立最小可复用的异步 HTTP/SSE Provider 基础设施，未修改 Phase 1 Models、`packages/autoagent-core/`、`src/autoagent/agent/__init__.py` 或任何只读文档；通过 `uv add --package autoagent-agent "httpx>=0.28,<1"` 仅增加 `httpx` 依赖并同步 `uv.lock`，未引入任何厂商 SDK。

### 1.1 源码结构（5 个文件，合计 396 行）

| 文件 | 行数 | 职责与公开契约 |
| --- | ---: | --- |
| `src/autoagent/agent/providers/base.py` | 16 | `LLMProvider(Protocol)`：结构化协议，包含 `ainvoke`、`astream`、`aclose`，无 `runtime_checkable`、无强制基类或附加属性 |
| `src/autoagent/agent/providers/errors.py` | 32 | 5 个基础异常：`ProviderError`、`ProviderNetworkError`、`ProviderTimeoutError(ProviderNetworkError)`、`ProviderAPIError(status_code, request_id)`、`ProviderProtocolError` |
| `src/autoagent/agent/providers/sse.py` | 118 | `SSEEvent(data, event=None)` 与 `iter_sse_events(chunks)`：增量 UTF-8 解码、BOM 处理、任意字节分块、CR/LF/CRLF（含跨块 `\r`+`\n`）、注释/心跳、多行 `data`、`event` 及 EOF 不派发未完成事件；不解析厂商 payload、不含 `id`/`retry`/重连 |
| `src/autoagent/agent/providers/http.py` | 200 | 普通 dataclass `HTTPRequestSpec`、最小 `LLMAdapter(Protocol)` 与 `HTTPLLMProvider`：组合 HTTPX `AsyncClient` 与无状态 `LLMAdapter`，支持自有/借用 Client 生命周期与异步上下文管理、并发请求与流式资源释放、外部 HTTP/JSON/UTF-8 安全错误转换与不含秘密的 `repr` |
| `src/autoagent/agent/providers/__init__.py` | 30 | 导出 11 个公开符号；`autoagent.agent` 与 `autoagent.agent.models` 仍不主动导入 `httpx` 或 `providers` |

### 1.2 设计边界遵守情况

- **未引入范围外设施**：无真实厂商 Adapter（Chat Completions / Responses / Anthropic / Gemini）、无 Embedding Provider、无厂商 SDK / LiteLLM、无 Transport 抽象、无 Connection/Config 包装类、无 Registry/Resolver/模型路由、无自动 Retry/Fallback/负载均衡、无专用 Core `ProviderOperator`。
- **HTTPX 原生优先**：URL 解析、Query 参数、Header、认证与连接池均直接使用 HTTPX 原生机制；`timeout=None` 时不传递 `timeout` 参数以保留 HTTPX 默认超时配置；注入外部 `client` 时直接借用、不修改配置、关闭 Provider 不关闭借用 Client。
- **信任内部契约与资源释放**：`HTTPLLMProvider` 不二次校验可信 Adapter 返回的 `LLMResponse`/`LLMStreamChunk`，不建立通用流式状态机；Adapter 中的程序异常与 `asyncio.CancelledError` 自然传播；流式调用在正常完成、异常、任务取消及 `contextlib.aclosing`/显式 `aclose` 时均确定性释放 HTTPX Response 与内部异步生成器。

---

## 2. 测试覆盖、Core 集成证据与示例

全部测试与示例均使用 `httpx.MockTransport` 及测试用轻量 Adapter 离线运行，无真实网络或 API Key 依赖：

1. **SSE 解析单元测试（`packages/autoagent-agent/tests/test_providers_sse.py`，3 项用例）**：
   - 单字节切分压力测试：覆盖 UTF-8 BOM、多字节中文与 Emoji 跨块、`\r\n`/`\r`/`\n`（含跨块 `\r`+`\n`）、`: keep-alive` 注释、`event:`、多行 `data:`、保留前导额外空格、裸 `data` 行、忽略 `id`/`retry`、透传原始 JSON 与 `[DONE]` 以及 EOF 未完成事件不派发。
   - 覆盖流中非法 UTF-8 字节与 EOF 截断 UTF-8 抛出 `ProviderProtocolError`。
2. **HTTP Provider 单元测试（`packages/autoagent-agent/tests/test_providers_http.py`，7 项用例）**：
   - 普通执行链与多模型复用：验证 method、相对 path、JSON body、单次 Header/Query、`stream=False` 及同一 Provider 调用两个不同模型。
   - 流式执行链与 Adapter 终态边界：验证分块 SSE → `LLMStreamDelta`/`LLMStreamItem`/`LLMStreamCompleted`、缺失终态（`ProviderProtocolError`）与远端流错误（`ProviderAPIError`）及响应流关闭。
   - 共享 Client 与并发：两个不同测试 Adapter 的 Provider 共享一个 `httpx.AsyncClient` 及认证配置，关闭其一不影响另一者继续调用；共享 Adapter 与多 Provider 并发执行 `ainvoke` + `astream` 无串扰。
   - 自有 Client 生命周期与安全 `repr`：验证 `api_key` Bearer 默认与显式 `Authorization`（大小写无关）优先、`timeout=None` 保留 HTTPX 默认超时、`repr` 不含凭证与 URL 密码、`async with` 关闭自有 Client。
   - 流资源释放：自定义 `_TrackingStream` 验证正常结束、流中异常、`asyncio.CancelledError` 取消传播及 `contextlib.aclosing` 提前关闭均关闭底层响应流。
   - 错误边界与防泄露：覆盖 `ConnectError` → `ProviderNetworkError`、`ReadTimeout` → `ProviderTimeoutError(ProviderNetworkError)`、HTTP 429 + `X-Request-Id` → `ProviderAPIError(status_code=429, request_id="req_429")`、非法 JSON / 非对象 JSON / 非法 UTF-8 → `ProviderProtocolError`，确认测试凭证不出现在异常消息中，且 Adapter 内部 `KeyError` 程序错误不被伪装为 `ProviderError`。
   - 导入隔离：干净子进程验证 `autoagent.agent` 与 `autoagent.agent.models` 导入时不加载 `httpx` 或 `providers`，`providers.__all__` 精确导出 11 个符号且无厂商 SDK。
3. **真实 Core Workflow 跨包集成测试（`tests/test_provider_core_integration.py`）**：
   - 将 `provider.ainvoke` 与 `provider.astream` 直接作为 `autoagent.core.Operator` 处理函数接入真实 `Workflow` / `Invocation`：
     - 普通调用链：`LLMRequest` → `Operator("llm", provider.ainvoke)` → `LLMResponse` → 下游 Operator 直接解析 `response.parse(Answer)` 并断言 `response.native`；
     - 流式调用链：`LLMRequest` → `Operator("llm_stream", provider.astream)` + `Stream(_LLMResponseReducer())` + `UserEvents(chunk=...)` → 归约为 `LLMResponse` 直接交给下游 Operator 消费，零 DTO 转换层、零 Core mock。
4. **可直接运行的无网络 Example（`packages/autoagent-agent/examples/http_provider_core_workflow.py`）**：
   - 离线通过 `httpx.MockTransport` 与真实 `autoagent.core` 运行 `HTTPLLMProvider` 的普通调用（同一 Provider 调用 `model-alpha` 与 `model-beta`）及流式调用（`StreamReducer` 归约为 `LLMResponse`）。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 新增 `httpx>=0.28,<1`，锁文件已由 `uv` 更新 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（19 passed, 0 warnings） | 9 项 Phase 1 Models + 10 项 Phase 2.1 Providers/SSE |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（19 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（699 passed, 0 warnings） | 19 项 agent + 4 项根 `tests/` Core 集成 + 676 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（22 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error packages/autoagent-agent/examples/core_models_workflow.py` 与 `http_provider_core_workflow.py` | 全部通过（exit 0, 0 warnings） | 普通与流式真实 Core Workflow 示例均正常输出并通过断言 |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制、未完成事项与后续说明

1. **未实现具体协议 Adapter**：本阶段按计划仅交付基础设施，OpenAI Chat Completions（Phase 2.2）、OpenAI Responses（Phase 2.3）及其他厂商协议与 Embedding Provider 均未实现。
2. **外部注入 Client 时的构造参数边界**：传入 `client` 时，`HTTPLLMProvider` 直接借用外部 `httpx.AsyncClient` 的 `base_url`、`headers`、`timeout` 与认证配置，`base_url`/`api_key`/`headers`/`timeout` 构造参数仅用于内部自建 Client 路径，不合并也不修改借用 Client。
3. **提前退出流式迭代的资源释放约定**：调用方在 `async for` 中提前 `break` 时需配合 `contextlib.aclosing(provider.astream(...))` 或显式 `await stream.aclose()` 以确保立即释放底层 HTTP Response，本实现不创建后台监控任务。
4. **未验证事项**：仓库未配置独立静态类型检查器（`mypy`/`pyright`），未执行独立静态类型检查；未进行真实远端 HTTP 服务或 API Key 联调。
5. **验收状态**：本报告仅记录实现与实测结果，不代表 Phase 2.1 已验收；提交至 `agent-rebuild` 分支供代码评审与项目负责人确认。
