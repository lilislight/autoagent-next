# Phase 2.3 需求与验收 — 标准 Responses Adapter

## 1. 目标

在 agent-rebuild 分支 Phase 2.2 审查通过代码基线 b0c2cc6 上，实现标准 OpenAI Responses 协议的最小可用子集，继续遵循 [DESIGN.md](../DESIGN.md) §5.10 与 AD-003。只做协议转换，不做全模型兼容。

参考官方 [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)、[Streaming events](https://developers.openai.com/api/reference/resources/responses/streaming-events)、[Reasoning guide](https://developers.openai.com/api/docs/guides/reasoning)。旧 agent 分支仅供参考，不恢复旧 DTO 或复杂兼容体系。

## 2. 模块和 Request

新增 providers/adapters/responses.py，公开 ResponsesAdapter（默认相对 path="responses"，可配置），实现现有 LLMAdapter.build_request / parse_response / parse_stream。复用 HTTPLLMProvider 与 SSE Parser，不新增依赖或基类。

| LLMRequest | Responses JSON |
| --- | --- |
| model / input / instructions | 同名 |
| tools | 平铺 function tool：type/name/description/parameters，strict=false |
| temperature / top_p / max_output_tokens | 同名 |
| output_schema | text.format：type=json_schema，name=response，schema 原样 |
| provider_options | 原生 JSON body 浅层覆盖 |
| 调用方法 | stream |

None 可选字段、空 tools 省略。Schema 不自动转换、不默认 strict；原生 tools/text 等可覆盖。已被原生 input/tools/text 覆盖的字段跳过通用编码；stream 最终由方法决定；不修改 Request。reasoning、include、store、previous_response_id 等通过 provider_options 显式传递，不自动注入、不做服务端状态管理。

## 3. Item 编解码与多轮回放

保持列表原始顺序，不合并相邻 Message 或工具调用。

| 统一 Item | Responses |
| --- | --- |
| LLMMessage | message，保留 role；文本 input_text 或合法的简洁消息；user 图片 input_image（image_url=data URL，detail=auto） |
| LLMToolCall | function_call，call_id/name/arguments |
| LLMToolResult | function_call_output，call_id/output（文本字符串） |
| LLMReasoning | reasoning，保留并回传原始标准 Item |

输出 message 的 output_text/refusal 按内容顺序映射为 TextContent；refusal 需要时保留原生类型，正常返回。原生 message id/status/phase（如存在）与 function_call id/status 按需保留用于合法回放，不能用 item id 替代 call_id；手工构造的 assistant 文本可用合法简洁消息，不虚构 id。原生输出消息回传时使用协议认可的消息结构（output_text 等），保持必要字段，DTO 当前文本/工具字段权威。不保留无用的整份 Response 副本；不建立通用元数据或合并框架。

**Reasoning 回放属于本阶段标准协议功能**：LLMReasoning.text 取可见 summary 文本（没有则 None），native 使用 {"protocol":"openai.responses","data":原始完整 reasoning item}。完整保留 id、summary、encrypted_content 及该 Item 的原生信息。输入遇到该协议原生 Reasoning 时按原样回传，不将摘要伪造为真实 reasoning，不解密、不生成虚假 ID 或签名。不具备可用原生 Item 的 LLMReasoning 明确报告本阶段无法编码，允许原生 input 覆盖。无需 provider_id、连接绑定或跨模型兼容检查。以同一服务的正常多轮调用为目标，使用 store=false 和 include=["reasoning.encrypted_content"] 的显式原生选项验证无状态回放（fixture 或可用真实服务），不将这些设为全局默认。

暂缓音视频、Hosted/Custom Tools、图片生成、非文本工具结果及其他未支持的 Item；无法表达的语义明确报告，不静默丢弃、不伪装为普通函数调用。保留原始 arguments 字符串，不解析业务 JSON。

## 4. Response 与 Streaming

Response.output 按原有顺序解码，不只读取第一条 message。标准 Usage：input_tokens/output_tokens/total_tokens，input_tokens_details.cached_tokens → cache_read_tokens，output_tokens_details.reasoning_tokens → reasoning_tokens；缺失 None，不推算。native 保留必要 id/status/incomplete_details 与原始 Usage；响应 model 优先，否则回退有效请求 model。

- status=completed：有 Function ToolCall 时 finish_reason=tool_calls，否则 stop。
- status=incomplete：保留可表达的部分结果，max_output_tokens→length、content_filter→content_filter、其他 reason 原值，缺失时 incomplete；不当成正常工具调用终态、不自动执行工具。有效部分输出不因截断而一律报错。
- failed/cancelled/远端 error：ProviderAPIError（安全说明）；非终态或必要结构损坏：ProviderProtocolError。不轮询后台任务。

Streaming 使用已有 SSEEvent，解析 JSON type；直接映射 response.output_text.delta、response.refusal.delta、response.function_call_arguments.delta、response.reasoning_summary_text.delta（以及标准 reasoning_text.delta 如出现）为 LLMStreamDelta，kind 分别 text、text、tool_arguments、reasoning；item_key 与协议 item_id 一致，保留 content_index/summary_index 对应关系。response.output_item.done 解码完整 Item，产生 LLMStreamItem；忽略不影响结果的标准生命周期/辅助事件，不把未知输出 Item 当成已支持。

**最终 response.completed / response.incomplete 中的完整 Response 为权威结果。** 直接复用普通响应解析，不重新聚合所有文本、参数或 Usage，不要求 Chat Completions 的 [DONE]。最终 output 中尚未发出 Item 的可补发一次，已发不重复；reasoning 最终原生信息以完整终态为准。唯一 LLMStreamCompleted 后结束。response.failed/error 或 EOF 缺少有效终态直接报告相应错误，不产生成功 Completed。状态只存在于单次 parse_stream 内，不引入公共 Accumulator 或事件框架。

## 5. 范围限制

保持 Phase 1 Models、Phase 2.1 Provider、Phase 2.2 ChatCompletionsAdapter、Core 与依赖不变。暂不提取跨协议公共基类、通用 native replay、模型能力表、厂商兼容扩展、服务端 Session/Conversation 管理、SDK、Embedding、Retry 或 Tools/Agent 框架。若真实标准协议与已验收契约存在冲突，提交最小复现和建议，不擅自修改其他模块。必要外部边界处理即可，不穷举内部误用。

## 6. 验收

使用标准协议 JSON/SSE fixtures 和 HTTPX MockTransport。

| 验收项 | 证据 |
| --- | --- |
| 普通 Request/Response | POST 路径、全部通用字段、user 图片、Function Tool、Schema 原样、provider_options 覆盖及输入不变 |
| 有序 Item | 多个 message/reasoning/function_call 的顺序与 tool result call_id 正确；原生 item id 与 call_id 不混淆 |
| Reasoning 多轮 | 原始 reasoning item（包含 encrypted_content、空 summary）经实际 DTO/Core 边界后与工具结果按原顺序回传；普通和流式都覆盖 |
| Streaming | 文本/推理/工具增量及 Item done，稳定 item_key，最终 Response 与普通解析一致，最终 Usage/完整 reasoning 以终态为准；不要求 [DONE] |
| 终态与错误 | completed、incomplete 正常保留输出、failed/error 及无终态 EOF 正确失败，拒答可见，不能表达的 Item 明确未支持 |
| Core 集成 | 真实 Workflow/Invocation/Operator/StreamReducer，普通和流式两轮工具调用（模拟工具），验证第二次 HTTP body 的历史与原生 reasoning 回放 |
| 并发 | 同一 Adapter 多次调用无单次状态串扰 |
| Example | 可运行离线示例，演示真实 Core 普通/流式调用及工具结果回传 |

真实 API smoke test 有凭证时可执行，不作为自动化测试前提；明确区分 fixture 与真实服务，不宣称未验证模型已支持。

## 7. 交付

遵循根与包级 AGENTS.md，运行 uv sync --all-packages、Agent 单元及隔离包测试、全量 pytest、ruff check/format、uv build --package autoagent-agent 与新增 Example（按 PHASE2.2 §5 的命令执行）。跨包测试放根 tests/。不规定行数或测试数量；既有无关格式差异如实记录，不扩大范围。

编写 docs/reports/REPORT-PHASE2.3-RESPONSES.md，记录实现、测试结果、实际协议范围和未验证事项。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews、AGENTS.md，不自行标记验收。提交并 push agent-rebuild，不合并其他分支。
