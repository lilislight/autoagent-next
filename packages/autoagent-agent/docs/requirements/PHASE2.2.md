# Phase 2.2 需求与验收 — 标准 Chat Completions Adapter

## 1. 目标与基线

基于 agent-rebuild 已验收 Phase 1 Models（07d49a0）和 Phase 2.1 Provider 基础设施（7c4f9ae，验收 353469f），按 [DESIGN.md](../DESIGN.md) §5.9 实现一个精简的标准 OpenAI Chat Completions Adapter。采用方案 C：先建立基础协议实现，实际模型/兼容服务的差异后续按需处理。

本阶段不是全模型兼容工程。以标准 API 的必要子集为准，不要求覆盖所有 OpenAI 模型、Gemini、DeepSeek、Claude 或 Gateway 的特殊行为。参考 [Chat Completions API](https://platform.openai.com/docs/api-reference/chat/create)、[Streaming API](https://platform.openai.com/docs/api-reference/chat-streaming) 的标准结构；旧 agent 分支仅参考实际协议转换经验，不搬回过时 DTO 或兼容体系。

## 2. 交付范围

- 新增 providers/adapters/__init__.py、chat_completions.py，公开 ChatCompletionsAdapter，默认相对 path 为 chat/completions，可显式配置。遵循现有 LLMAdapter 三个方法，POST HTTPRequestSpec；无网络或凭证管理。
- Request：标准 model/messages/function tools/temperature/top_p/max_completion_tokens/response_format、文本及 user 图片 data URL；instructions 前置 system。可选字段 None 和空 tools 按设计省略。
- provider_options：普通 JSON body 浅层覆盖；原生字段覆盖时跳过对应通用转换；stream 由调用方法决定；流式默认请求 include_usage，可被原生 stream_options 覆盖。保持 Request 不变。
- Messages：按顺序组装 assistant message 和相邻 ToolCall；多个 ToolCall 同组，ToolResult 以 tool_call_id 回传；连续独立 Assistant Message 保持边界，不引入 group_id 或合成标识。原始工具 arguments 不解析。
- Response：标准单 Choice、文本/Function ToolCall、finish_reason 原值、标准 Usage、可见拒答。保留必要 native 响应元数据，不实现通用 native 回放。结构化输出只传递 Schema，不自动改写或业务解析。
- Streaming：按 index 累积多 ToolCall、文本/拒答和工具参数增量，正常处理末尾 usage-only chunk；发出 Delta/Item/Completed，最终响应与普通解码语义一致，终态完整才成功。局部状态，不建立通用 accumulator。
- 通过已有 HTTPLLMProvider 与真实 Core Workflow 验证普通、流式和多轮 Tool Calling；提供可直接运行的离线 Example。

## 3. 明确不在本阶段

不实现非标准 reasoning_content/reasoning、Gemini Thought Signature、加密 Reasoning 回放、非标准 Usage、native 通用 envelope/身份绑定/递归合并、模型参数别名和自动能力判断、跨模型历史投影、音视频、多 Choice、Hosted/Custom Tools、Responses、Embedding Provider、SDK/LiteLLM、Adapter 扩展框架或预建厂商子类。暂不创建公共基类和共享工具模块；实际重复或差异出现再处理。

不修改 Phase 1 Models、Phase 2.1 Provider 基础设施、Core 或依赖。若确有阻塞，以真实协议 fixture 报告最小问题和改动建议，不擅自改变已验收契约。对于当前明确无法表达的输入/输出，使用简洁错误说明，不静默丢失或假装支持；不增加通用验证框架或穷举内部代码误用。普通程序错误自然传播。

## 4. 验收证据

以标准协议 fixture 和 HTTPX MockTransport 为主要证据，测试聚焦功能与真实集成。

| 验收项 | 最小证据 |
| --- | --- |
| 普通调用 | 实际 POST path/body、文本和图片输入、instructions/roles、可选参数、单 Choice 文本/工具响应；finish_reason、Usage 与缺失值处理 |
| Options 与 Schema | 原生参数透传和覆盖；原生 messages/tools/response_format 覆盖时跳过对应编码；方法决定 stream；Schema 原样传递、不自动 strict |
| 多轮工具 | 一次返回两个 Function ToolCall，原始参数字符串、call_id 与 ToolResult 正确关联；下一次请求包含原历史与正确组合的 assistant/tool 消息，连续独立 assistant 消息保持边界 |
| 流式 | 文本、交叉多工具增量、按 index 聚合、末尾 usage-only chunk、稳定 item_key、完整唯一 Completed；普通/流式输出语义一致 |
| 外部错误与范围 | 代表性 malformed JSON/缺失终态/远端错误；有效拒答或截断正常返回；多 Choice 或不能表达的内容明确不支持 |
| Core 集成 | 真实 Workflow/Invocation/Operator/StreamReducer，通过实际 HTTP Provider 和 ChatCompletionsAdapter 完成普通及流式多轮工具调用；模拟工具函数即可，不实现 Tools 或 Agent 框架 |
| 并发与复用 | 同一 Adapter/Provider 并发请求中间状态独立，沿用已验收共享 Client 与资源释放契约 |
| Example | 无网络可运行示例展示标准普通/流式调用及工具结果回传；尽量使用真实 Core Workflow |

不要求真实 API Key、多个模型兼容测试或 benchmark。若有可用凭证，可独立执行真实标准 API smoke test；报告必须区分 mock 与真实服务验证，不宣称未测试模型已支持。

## 5. 交付与验证

遵守根和包级 AGENTS.md。运行：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行新增 Example；既有无关 Markdown 格式差异如实记录，不扩大修改范围。跨包测试放根 tests/。不规定行数或测试数量。

在 docs/reports/REPORT-PHASE2.2-CHAT-COMPLETIONS.md 记录实现、协议范围、测试/示例结果、未验证事项及实际限制。不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews、AGENTS.md，不自行标记验收。提交并 push agent-rebuild，不 merge 其他分支。
