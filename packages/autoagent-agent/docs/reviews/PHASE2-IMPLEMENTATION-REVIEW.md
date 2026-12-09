# Phase 2 — Provider 实现审查报告

## 1. 审查基线与结论

- 审查对象：`lilislight/autoagent-next`，`agent` 分支，提交 [56c7012](https://github.com/lilislight/autoagent-next/tree/56c701273d9656be8e7d5aef642f88a445e87012)。
- 设计基线：`660f641`；[DESIGN.md](../DESIGN.md) §5、[PHASE2.md](../requirements/PHASE2.md)、[DECISIONS.md](../DECISIONS.md)、[设计评审](PHASE2-DESIGN-REVIEW.md)。
- 范围：本阶段新增的 9 个 Provider 源文件、4 个测试文件的覆盖信息、依赖变更及[实现报告](../reports/REPORT-PHASE2-PROVIDERS.md)。
- 方法：固定提交的远程源码静态审查及独立的基础库行为验证。当前环境无法直接 clone/pull 仓库；未独立执行锁定环境下的仓库测试、构建、Lint 或真实 API 联调。以下复现输入是源码可推导的回归场景，不冒充已经执行的仓库测试。

**结论：架构符合已确认设计，保留当前整体实现；存在需要修复的协议正确性问题，建议修复后重新评审并由负责人验收。**

本轮共 2 项 P1、6 项 P2、1 项 P3。P1 为优先处理的正确性问题；P2 包含明确缺陷及需负责人选择的契约问题；P3 为局部维护性建议。本文不是新的已批准需求，不授权修改 Phase 1 公开契约。

实现中的 HTTPX + Provider/Adapter 组合、独立 SSE 解析、单次流状态隔离、Client 所有权、Options 浅层合并及方法决定 streaming 等基础方向应继续保留。不要为了修复下列问题重新引入全局参数黑名单、能力数据库、厂商 SDK、额外 Transport 层或复杂继承体系。

## 2. 审查发现

下文源码位置相对于 `packages/autoagent-agent/src/autoagent/agent/providers/`，行号固定于审查提交。

### R1 — Chat Completions 多候选响应被静默丢弃或混合（P1）

位置：`openai_chat.py:190–199, 420–434, 440–511`。

普通响应直接选择 `choices[0]`，不处理剩余候选；流式同样只取每个 SSE payload 的第一项，未区分候选 index。由于不同候选可分批到达，其 Delta、工具调用及 finish_reason 可能被累积到同一个响应。

例如原生 Options 允许 `{"n": 2}`，若收到候选 0 的 A1、候选 1 的 B1、候选 0 的 A2，则当前实现可能返回 A1+B1+A2。对于含 ToolCall 的候选，混合甚至会关联错误的调用参数。

- 已确认：当前源码没有候选隔离或多候选结果的明确处理，存在静默丢失/混合。
- 需确认：Phase 1 单 Response 契约如何表达多候选；是只支持单候选结果并对实际收到的多候选明确报告不可表达，还是未来扩展结果契约。不得擅自禁止 Options 中的 n，也不得未经批准改成多 Response 接口。
- 回归场景：普通响应包含两个候选；流式单个事件含多个候选；不同 index 分别到达；不同候选有相同 tool index。确保不混合、不无提示截断。保留合法单候选及 usage-only 事件。

### R2 — 非终态响应被返回为正常终态（P1）

位置：`openai_responses.py:170–195, 216–246, 373–393, 784–805`；`openai_chat.py:315–320`。

Responses 仅显式处理 status=failed，其余状态若有 output list 即可构建 LLMResponse；queued、in_progress、cancelled 或缺失状态都可能被映射为 finish_reason=other。Chat 普通响应缺失 finish_reason 也直接得到 other。

例如原生 Options 传入 background=true，服务端返回 queued、output=[] 时，ainvoke 可能直接返回一个看似已完成的 Response。当前接口约定返回完整终态结果，不包含后台任务轮询能力。

- 已确认：非终态与未知终止原因未被正确区分。
- 修复目标：正常 completed/incomplete 等协议终态应保持既有语义，包括拒答、截断及未知但确属终态的结束原因。实际非终态、失败或缺失必要终态的响应不得伪装为成功；以明确的协议/不支持错误表达当前边界。不新增后台任务系统，不对 background 等原生参数设黑名单。
- 回归场景：queued/in_progress/cancelled/failed、缺少必要状态的 Responses；普通 Chat 缺少 finish_reason；流式终态事件携带不一致状态。验证正常截断、拒答和工具调用不被误判为失败。

### R3 — reasoning.enabled 被静默忽略（P2）

位置：`openai_chat.py:146–154`、`openai_responses.py:130–138`。

Phase 1 的 LLMReasoningOptions 含 enabled、effort、budget_tokens。目前两个 Adapter 只映射 effort，并显式拒绝 budget_tokens；enabled=True/False 没有任何处理。

调用者显式设置 enabled=False 时，框架仍可能发出默认启用推理的请求。此问题与某个模型是否支持关闭推理不同：当前 Adapter 根本没有表达该意图。

- 修复目标：根据实际协议可表达性映射 enabled，或明确报告无法表达。不得静默忽略，不维护模型名能力白名单，不随意猜测各模型支持的 effort 值。
- 对原生 Options 中显式提供的协议参数，保持已批准的 body 覆盖语义；不要将此修复扩展成对原生 body 的通用语义检查。
- 回归场景：enabled=None/True/False；与 effort 同时指定；合法的原生覆盖。若组合存在协议无法表达的语义，清晰记录其原因。

### R4 — 音频格式及流式 Base64 聚合可能错误（P2）

位置：`openai_chat.py:253–269, 466–486, 540–562`。

非流式和流式 AudioContent 都固定 mime_type="audio/wav"，但请求可通过 output_options.audio 或原生 Options 指定其他格式。实际 MP3/PCM 等音频会被错误标记。

流式实现直接拼接 Base64 字符串。若服务端提供独立 Base64 编码的音频块，含 padding 的片段直接拼接不等于拼接对应字节。独立 Base64 行为可复现；真实服务的分块方式尚需按协议验证，不能把假设当作已确认线上故障。

- 修复目标：按实际发送的请求配置及协议返回信息确定音频格式，考虑 Options 覆盖。不能无依据默认所有音频为 WAV。根据目标协议实际分片定义正确聚合，并避免不必要的媒体转换。
- 回归场景：WAV 及至少一种非 WAV 格式；由原生 Options 覆盖音频格式；多个含 padding 的独立片段或协议定义的连续编码片段；核对最终数据解码后的字节及 MIME。验证普通与流式最终响应语义一致。

### R5 — 匿名连接跳过 Native Data/ProviderSource 的身份检查（P2）

位置：`_openai_common.py:73–109`；`http.py:104–139, 377–412`；`openai_chat.py:217, 355`；`openai_responses.py:655`。

Provider 的 provider_id 可为 None。检查函数仅在当前 provider_id 不为 None 时检查连接身份，解码则以 protocol 作为匿名身份的 fallback。

两个不同 URL 或账户的匿名 Provider 因此可能将对方生成的加密推理、Provider 文件引用等当作可回放数据，protocol 相同并不意味着连接相同。

- 已确认：匿名连接缺少可靠连接级身份语义。
- 需确认：匿名连接的原生回放范围及身份生成/指定方式。可考虑只在涉及连接专属数据时要求明确身份，或其他能够正确区分连接的方式。普通文本调用不应因此被强制要求全局 ID；不得随意改变 provider_id 的公开语义。
- 回归场景：两条同协议不同连接；有 ID 与匿名连接组合；同连接回放；不同连接的 ProviderSource。确认身份不明或不匹配时不会误发连接专属数据。

### R6 — Strict Structured Output 与普通 Pydantic Schema 的实际兼容性（P2）

位置：`openai_chat.py:108–124, 921–932`；`openai_responses.py:90–104, 637–646`；Phase 1 `models/llm.py` 的 LLMJsonSchemaFormat.from_type。

当前直接传递 JSON Schema，from_type 默认 strict=True。普通 Pydantic BaseModel 生成的 schema 未必包含 additionalProperties=false，具有默认值的属性未必列在 required 中。OpenAI strict 模式对这些字段有更具体的要求。

最小场景：

```python
class Answer(BaseModel):
    score: int


fmt = LLMJsonSchemaFormat.from_type(Answer)
```

独立 Pydantic 验证表明普通模型 schema 可以缺少 additionalProperties=false。当前离线 fixture 主要验证 wire body 字段存在，不能证明真实 strict API 接受该 schema。V2 曾通过 SDK 的 strict schema 转换工具处理此类问题。

- 已确认：当前没有 strict schema 编译/准备步骤。真实服务端接受情况尚未在线验证。
- 需确认：由 Adapter 进行必要的协议 schema 编译，还是要求调用者提供已满足 strict 协议的 schema。需权衡 optional/default 字段语义、嵌套对象及引用，不能擅自更改用户 schema 的业务语义。
- 不恢复独立 JSON Schema 校验系统，不引入厂商 SDK，不对原生 Options 中显式提供的 schema 再进行额外通用转换。
- 回归场景：普通 Pydantic 模型、嵌套模型、带默认值/可空字段、strict=False、已符合协议的原生 schema、严格 Tool Definition。以真实协议 fixture 和可选真实 API smoke test 验证所选方案。

### R7 — Native Data 回放与未知内容保留不完整（P2）

位置：`openai_responses.py:418–490, 659–718, 720–781`；`openai_chat.py:274–310, 637–764`。

Responses 对 reasoning 及未知顶层 item 使用完整原生载荷，方向正确。但 message.content 仅映射 output_text/refusal，其他 content 类型被静默忽略；只有未知 content 的 message 甚至可能整体消失。已知 Message/ToolCall 的原生扩展信息没有统一保留与回放路径。Chat ToolCall 同样丢弃额外字段。

Chat 输入编码还将连续 assistant 消息合并到 pending_assistant。Reasoning、Message、ToolCall 需要按模型响应分组，但两个独立的 assistant 消息未必属于同一组。当前实现无法完整区分其来源。

- 已确认：存在静默丢弃未知内容与额外字段的路径；已知类型的 Native Data 处理不一致。
- 修复目标：对于已支持的同协议回放保留所需原生信息；无法统一映射的内容应通过既有 Native Data/ProviderItem 保留，或明确说明无法表达，不得伪装成普通 ToolCall 或静默丢失。避免同时保存多份不必要的大载荷。
- 需确认：独立 Assistant Message 的分组边界及原生载荷与已修改公共字段冲突时的权威来源。不要为解决此问题擅自改变 Phase 1 Item 结构。
- 回归场景：Responses message 同时含已知/未知 content、仅未知 content、带协议扩展字段的 tool call；同协议回放；连续独立 assistant 消息与同一模型响应的多个 ToolCall 分组。拒答历史投影仍属于后续阶段，不要求本阶段新增历史系统。

### R8 — Header 合并与凭证脱敏覆盖不完整（P2）

位置：`http.py:41–90, 141–147, 175–230, 323–325, 414–420, 447–502`。

当前 Header 合并使用普通 dict.update，无法保证 HTTP header 名称大小写不敏感的覆盖语义。例如 Adapter 使用 authorization，连接配置使用 Authorization，可能同时发送两个值。独立 HTTPX 行为验证表明不同大小写键可产生重复 header。

错误脱敏仅检查 self._api_key 和 ProviderError.message；通过 headers 或注入 Client 配置的认证信息未纳入该逻辑，error_code/error_type 等附加字段、非流式 2xx 远端错误、异常链也可能存在未处理路径。repr 中包含 base_url，若 URL 本身包含凭证也需考虑。

- 修复目标：使用 HTTPX Headers 等现成能力确定大小写不敏感的合并及连接配置优先级。避免重复认证 header。
- 在合理边界内保护已知凭证及错误输出，覆盖 api_key、连接认证 headers、注入 Client 的可识别凭证及相关错误路径；保留适用的原始异常链和错误诊断信息。不要声称可识别任意自定义 Auth 的内部秘密，也不要通过 body 参数名黑名单或任意扫描所有业务响应来实现。
- 回归场景：大小写不同的同名 Header；连接和注入 Client 的认证配置；远端错误回显已知凭证；非流式与流式错误；repr 与异常属性。必要时明确不可完全控制的外部认证实现边界。

### R9 — Chat 流式与非流式最终解码重复且存在语义差异（P3）

位置：`openai_chat.py:181–344, 346–593`。

普通响应与流式终态分别构造 Message、Reasoning、ToolCall、AudioContent 和 LLMResponse。已出现字段不一致：非流式有部分 ToolCall 字段检查，流式可能使用空 id/name；非流式保留部分 annotations，流式不保留；音频及原生数据处理各自实现。

- 建议：优先结合 R1/R4/R7 的修复抽取必要的共享终态解码逻辑。可以累积协议数据后复用 parse_response，也可以抽取较小的纯函数；不限定内部形态。
- 验收以结果语义一致性为准，而不是强制减少行数或完全消除所有重复。对于服务端实际未提供的字段，不要求凭空重建。
- 回归场景：语义等价的普通 JSON 和 SSE fixture；文本、推理、多个工具调用、音频、usage、finish_reason 等应得到一致的最终结果。

## 3. 其他局部简化建议（非阻塞）

`http.py` 中 HTTPLLMProvider 与 HTTPEmbeddingProvider 的 Client 初始化、所有权、普通请求发送、错误处理及 JSON 解码存在重复。可以结合实际修复提取少量共享函数；不要求建立新的 BaseHTTPProvider、ClientManager 或通用执行器，不作为独立验收门槛。

两个主要 Adapter 的代码量较大，但协议处理本身有必要复杂度。不要用行数或机械分层判断质量，不因压缩代码删减已经承诺的行为。

## 4. 建议处理顺序与边界

| ID | 优先级 | 类型 | 建议 |
| --- | --- | --- | --- |
| R1 | P1 | 输出正确性 + 契约选择 | 优先确定单 Response 的多候选处理，再修复 |
| R2 | P1 | 终态正确性 | 按现有终态契约修复 |
| R3 | P2 | 公共字段映射 | 明确协议映射或不支持 |
| R4 | P2 | 音频数据正确性 | 按实际格式及分片语义修复 |
| R5 | P2 | 连接身份契约 | 先确认匿名身份及回放规则 |
| R6 | P2 | 协议兼容性 + 责任选择 | 先确认 strict schema 准备职责 |
| R7 | P2 | 信息保留 + 分组语义 | 修复静默丢失；分组/权威来源变更先确认 |
| R8 | P2 | HTTP 连接及凭证处理 | 按现有连接边界修复，明确脱敏能力 |
| R9 | P3 | 一致性与维护性 | 结合必要修复局部简化 |

R1、R5、R6、R7 中的契约选择由负责人确认。其他明确缺陷可在现有契约内提出修复；涉及公开行为改变时同样先取得批准。禁止仅为通过测试而增加无依据限制或修改需求来适配实现。

## 5. 验证与验收状态

实现报告记载：Agent 测试 50 passed（14 Models + 36 Providers），隔离测试 50 passed，工作区测试 379 passed，Ruff Check 及 Package Build 通过。工作区 Format 存在 3 处既有文档差异。测试基于 MockTransport 与离线 fixture，未执行真实 API 联调或独立静态类型检查。

上述是实现方报告的结果，不是本轮独立复跑证据。本轮重点发现的边界场景尚需加入针对性回归；修复后按 AGENTS.md 执行与改动相称的验证，并在报告记录实际结果。建议有条件时补充少量真实 API smoke test（普通生成、流式、工具、结构化输出、Embedding），不要求把真实凭证加入单元测试或仓库。

**Phase 2 状态：实现已提交、审查发现待处理、未正式验收。** 保留当前架构及 Phase 1 契约，不进行无关重构。本审查记录不修改 DESIGN、DECISIONS、ROADMAP 或正式需求。

## 6. 复核补充与负责人确认口径（2026-12-09）

经复核并与负责人确认，本轮修复按以下精简口径执行，保持整体架构与 Phase 1 Models 不变，不引入参数黑名单、能力数据库、厂商 SDK 或额外校验依赖：

1. **R1（Chat 多候选）**：当前为单 `LLMResponse` 契约。仅支持单候选（`index == 0`）；普通响应 `len(choices) > 1` 或流式出现 `choice.index != 0` / 多候选时直接抛 `ProviderUnsupportedError`，不静默丢弃、不混拼，也不禁止原生 Options 中的 `n`。
2. **R2（非终态响应）**：Responses 收到 `queued`/`in_progress`/`cancelled` 或缺失 `status`、Chat 非流式缺失 `finish_reason` 时，直接抛 `ProviderProtocolError` / `ProviderUnsupportedError`，不伪装为 `finish_reason="other"`；正常 `completed`/`incomplete`（含拒答、截断、工具调用）保持既有终态语义。
3. **R3（`reasoning.enabled`）**：显式传入协议无法表达的 `enabled` 语义（如 `enabled=False`，或无对应协议字段可表达的组合）时明确抛 `ProviderUnsupportedError`，不静默忽略。
4. **R4（音频 MIME 与流式 Base64）**：按实际发送的音频格式（含 `provider_options` 覆盖后的最终配置）确定 `mime_type`；流式多段独立 Base64 音频块按字节正确拼接后再编码，避免含 padding 片段直接字符串拼接导致损坏。
5. **R5（匿名连接 `provider_id=None`）**：普通调用继续允许 `provider_id=None`；当请求包含连接专属的 `ProviderSource` 或需要同连接校验的 `LLMNativeData` 而当前 Provider 为匿名时，直接抛 `ProviderUnsupportedError` 提示显式配置 `provider_id`。
6. **R6（OpenAI `strict=True` Schema 兼容）**：在 OpenAI Adapter 中增加轻量纯函数 helper，仅在 `strict=True` 时对发送副本中的 `type == "object"` 节点补全 `additionalProperties: false`（不修改原始 Request/Schema 对象，不引入 `jsonschema`，不对 `provider_options` 原生覆盖做额外加工）。
7. **R7（未知内容保留与 Chat 连续 assistant 分组）**：Responses `message.content` 遇到未知内容块时不静默丢弃（通过 `LLMProviderItem` / 原生数据保留或明确报不支持）；Chat 输入遇到连续独立的 `LLMMessage(role="assistant")` 时先 flush 前一条消息，不强行拼接为单条消息（仅将同一轮的 `LLMReasoning` + `LLMMessage(assistant)` + `LLMToolCall` 合并）。
8. **R8（Header 大小写与凭证脱敏）**：改用 `httpx.Headers` 做大小写不敏感合并，防止重复认证 Header；脱敏覆盖 `api_key`、连接认证 Header 及 `base_url` 中可能包含的凭证。
9. **R9（Chat 流式/非流式一致性）**：流式补齐 `tool_calls` 的 `index`/`call_id`/`name` 校验（畸形字段抛 `ProviderProtocolError`）及 `annotations` 保留，并结合 R1/R4/R7 适当复用共享解码逻辑。
10. **Timeout 保持不变**：`HTTPLLMProvider` / `HTTPEmbeddingProvider` 默认 `timeout=None`（关闭底层默认超时）是有意设计，总超时与重试交由上层 `autoagent-core` 的 `TimeoutPolicy` / `RetryPolicy` 统一治理，本次不改动默认超时行为。
