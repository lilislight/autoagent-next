# Phase 2.1 需求与验收标准 — Provider 基础设施

## 1. 基线与目标

在 agent-rebuild 分支已验收 Phase 1（代码 07d49a0，验收 59b9b5e）基础上，按照 [DESIGN.md](../DESIGN.md) §5 实现最小可用的 LLMProvider / HTTPLLMProvider 基础设施。旧 agent 分支的 Phase 2 实现仅作参考，尤其可复用正确的 SSE 解析逻辑；不要搬回过时 Models 适配、复杂错误/秘密扫描、配置合并或协议兼容逻辑。

本阶段不实现真实厂商 Adapter；用简洁的测试/示例 Adapter 验证通用执行链。Phase 1 Models、Core 及既有公开契约保持不变。

## 2. 交付范围

- base.py：LLMProvider Protocol（ainvoke、astream、aclose），不要求继承或 runtime_checkable。
- http.py：普通 dataclass HTTPRequestSpec、最小 LLMAdapter Protocol、HTTPLLMProvider，字段与方法按 DESIGN §5.3。Adapter 不访问网络或持有凭证；单次调用状态独立。
- HTTPX 原生 AsyncClient：内部创建/外部注入、连接池复用、普通 JSON 请求和 SSE 流式调用、异步上下文管理。注入 Client 时使用其自身连接配置；不修改其配置、不关闭借用 Client。一个 Provider 一个 Adapter，多模型共享协议；多个 Provider 可共享同一 Client、同一 Adapter 可跨 Provider 复用。
- sse.py：SSEEvent(data, event) 与 iter_sse_events，正确处理网络字节分块、UTF-8、换行和事件边界，不解释厂商 payload，不处理重连。
- errors.py：DESIGN §5.7 的五个基础异常，处理 HTTP/网络/超时/协议错误及必要状态信息；取消与普通程序错误自然传播。安全错误说明，不回传敏感原始信息，不实现复杂脱敏框架。
- providers/__init__.py：清晰公开接口；保持 autoagent.agent 和 models 的既有轻量导入行为。
- 通过 uv 增加 HTTPX 依赖，不增加厂商 SDK，不手改 uv.lock。

不增加 Transport 层、Connection/Config Model、Registry、Resolver、模型绑定、自动 Retry/Fallback、负载均衡、能力数据库、通用协议状态机、专门 Core ProviderOperator。Embedding Provider、OpenAI/Anthropic/Gemini 等具体协议、OpenAI SDK、LiteLLM 都不在本阶段。不要预建无用目录和占位实现。

## 3. 实现原则

依赖 HTTPX 和 Python 已有能力，避免重复实现网络设施。内部可信 Adapter 按契约生成 Stream Chunk；Provider 无需重复检查 Completed 或业务字段。外部不可信 JSON/SSE 和 HTTP 错误在对应边界处理。真实协议终态验证归 Adapter，不伪造成功。正常完成、异常、取消及显式关闭流时释放 Response；Provider 仅关闭自有 Client。调用者 break 后需要显式关闭流，不增加监控任务。

不在 HTTP 层理解 native/provider_options/工具或媒体字段。不存在实际协议需求时，不为未来 Adapter 提前增加接口参数、包装和 Hook。若发现已验收契约存在实际阻塞，复现并报告，不擅自修改 Models/Core 或扩展范围。

## 4. 代表性验收

使用 HTTPX MockTransport 与测试用简单 Adapter，不依赖真实网络、API Key 或真实厂商实现。测试按功能组织，不穷举内部误用。

| 验收项 | 最小证据 |
| --- | --- |
| 普通执行链 | 实际 HTTPX 请求的 method、相对 path、body、必要 Header/Query 与最终 LLMResponse 正确；调用模式传入 Adapter |
| 流式执行链 | SSE 字节分块解析、Delta/Item/Completed 正常流转；用测试 Adapter 展示一次缺失必要终态/远端失败的处理，Provider 不额外建立业务状态机 |
| 连接与协议复用 | 同一 Provider 调用两个模型；两个不同测试 Adapter 的 Provider 共享一个 AsyncClient，认证与连接配置共用；关闭一个借用者不影响另一个；共享 Adapter 的并发请求无串扰 |
| 资源所有权 | 自有 Client 关闭、借用 Client 保持可用；流正常完成、失败、取消及显式提前关闭时 Response 释放 |
| 基础错误 | 代表性网络/超时/HTTP 状态/无效 JSON 或 SSE 解码错误；取消正常传播，程序错误不被伪装为 ProviderError，不暴露测试凭证 |
| SSE 基础 | UTF-8 跨块、CR/LF/CRLF、注释、多行 data、空行派发、未完成 EOF，不解析厂商事件 |
| Core 集成 | 根 tests/ 通过真实 Workflow、Invocation、Operator、StreamReducer 运行 HTTP Provider 的普通与流式调用，直接传递 Phase 1 DTO，不 mock Core、不加 DTO 转换层 |
| 可运行 Example | packages/autoagent-agent/examples/ 下无网络示例，展示普通与流式 Provider 调用，最好直接在真实 Core Workflow 运行 |
| 包与依赖 | 只增加 HTTPX，Provider 可独立于 Core Runtime 调用，顶层与 Models 导入不创建网络资源；调整旧 import-isolation 测试仅在实际需要时 |

## 5. 验证与交付

遵循根和包级 AGENTS.md，执行：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行新增 Example；既有无关 Markdown 格式差异或环境阻塞如实记录，不扩大修改范围。无需 benchmark 或真实 API 调用。

在 docs/reports/REPORT-PHASE2.1-PROVIDERS.md 记录实际实现、测试命令及结果、Core 集成证据、未验证事项和限制。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews、AGENTS.md，不自行标记验收。提交并 push agent-rebuild，不 merge main/core/agent。验收后再讨论具体 Chat Completions Adapter。
