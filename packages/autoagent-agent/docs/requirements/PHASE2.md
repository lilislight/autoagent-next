# Phase 2 需求与验收标准 — Provider 适配层（`providers`）

> 状态：设计已评审并经负责人确认，待实现。
>
> 设计基准：[DESIGN.md](../DESIGN.md) §5；Phase 1 已验收的 Models；[设计评审记录](../reviews/PHASE2-DESIGN-REVIEW.md)。[原始草案](PHASE2-PROVIDER-DRAFT.md) 仅作历史参考，冲突时以当前 DESIGN 和本文件为准。

## 1. 目标与实现原则

使用原生 `httpx` 实现轻量、厂商中立、可扩展的模型调用基础设施。通过通用 HTTP 执行逻辑与可替换 Protocol Adapter，将现有统一 Request/Response 映射到具体 API。

- 不使用 OpenAI SDK、Anthropic SDK、LiteLLM 等作为本阶段依赖。
- 不依赖 Core Runtime、Host、Session、Harness 或未完成的 Core 功能。
- 不新增通用 Transport 层、多层 Provider 继承树、全局参数黑名单或模型能力数据库。
- 保持 Phase 1 Models 不变。发现真实协议表达缺陷时提供具体 fixture、语义影响和最小修改建议，先取得负责人确认。
- 本文件规定外部行为和职责，不强制具体目录布局、辅助类、Decoder 形态或机械导入限制。

## 2. 交付范围

### 2.1 基础接口与架构

分别提供 LLMProvider、EmbeddingProvider 统一接口：

```python
class LLMProvider(Protocol):
    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...
    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...
    async def aclose(self) -> None: ...


class EmbeddingProvider(Protocol):
    async def ainvoke(self, request: EmbeddingRequest) -> EmbeddingResponse: ...
    async def aclose(self) -> None: ...
```

以上为行为接口示意，不强制使用 Protocol 或 ABC。允许自定义非 HTTP Provider，不要求所有 Provider 支持 LLM 和 Embedding 两类能力。

- HTTP Provider 组合 Adapter 与 AsyncClient，负责连接、认证、请求执行、资源和错误管理；一个实例可访问其连接支持的多个模型。
- Adapter 负责协议映射，不访问网络或持有 Client/凭证，不保留单次调用的可变状态。
- 请求描述支持自定义 path、method、协议 headers、query params、JSON body，以适应后续异构 API。连接与认证配置保持独立。
- SSE 解析器独立于厂商协议，至少输出 event/data。
- LLM 和 Embedding 复用必要的 HTTP 基础设施即可，不强制共享复杂基类。

### 2.2 首批 Adapter

| 协议 | 交付要求 |
| --- | --- |
| OpenAI-compatible Chat Completions | 普通及流式调用，文本、工具、可表达的推理、输出格式、Usage、多模态及原生扩展 |
| OpenAI Responses | 普通及流式调用，平铺有序输出、工具、推理及原生项、输出格式、Usage、多模态 |
| OpenAI-compatible Embeddings | 普通调用，文本单条及批量、索引、维度及浮点/Base64 等协议返回表示、Usage、原生选项 |

已声明支持的功能必须正确映射。协议无法表达的统一请求应明确报告不支持；例如首批 Embeddings Adapter 遇到不支持的多模态 EmbeddingItem。无需在本阶段实现所有厂商特有变体或所有模态，也不得宣称所有兼容服务已经完整适配。

### 2.3 调用模式

| 方法 | request.streaming | 实际调用 |
| --- | --- | --- |
| ainvoke | False | 非流式 |
| ainvoke | True | 非流式 |
| astream | False | 流式 |
| astream | True | 流式 |

方法本身决定模式，不报冲突错误、不隐式切换，不改变 Request；Embedding 不提供 Delta 流。

### 2.4 Provider Options

每次调用按以下顺序生成新的 JSON body：

1. 编码统一 Request 公共字段。
2. 合入 protocol 匹配且 provider_id 为 None 的通用选项。
3. 合入 protocol 与 provider_id 均匹配的连接专属选项。
4. 最后根据调用方法设置协议实际流式模式（首批 LLM 协议的 stream 字段）。

第 2、3 步各自按声明顺序浅层合并，后者优先；同名嵌套对象整体替换。无关协议或连接的选项不参与合并。

允许原生 Options 覆盖普通协议字段，包括 model、input/messages、tools 等；这是调用者显式使用的协议逃生口，实际发送的数据可以与统一 Request 的相应字段不同。只允许 Options 进入 JSON body，不将其解释为 URL、HTTP method、header、query、认证、timeout 或 Client 配置，也不为此建立字段名黑名单。调用模式最终不受 Options 中 stream 值控制。

`routing` 作为上层提示不进入 API；Request 及其嵌套数据不被 Provider 原地修改。Adapter 应保证可表达的统一请求得到正确编码，不用未经证实的厂商/模型能力约束阻断合法调用。对原生 body 逃生口不新增通用语义检查，由调用者及服务端承担相应协议语义。

### 2.5 Streaming

- SSE Parser 正确处理网络分块、UTF-8、空行边界、多行 data、event 字段及注释/心跳；不在 Parser 中解释 JSON、[DONE] 或厂商事件。
- Adapter 针对每次调用独立累积状态；可使用单次 Decoder、Async Generator 或等价方式，不限定 feed/finish 方法签名。
- Chat Completions 等增量流累积文本、Tool Arguments、Reasoning、拒答和 Usage 等必要信息；Responses 等具备服务端最终 Response 的流优先解码权威终态。
- 终态 Usage 即使晚于文本结束到达也要正确保留。成功流仅一个 LLMStreamCompleted，且其后无 Chunk。缺失必要终态、异常中断、远端失败不得伪造正常完成。
- Delta/Item 用于过程观测，不要求每种协议都提供完全相同的中间事件。
- 拒答片段在单次流内部累积，最终落入 Completed.response.refusal；不新增 RefusalContent 或 refusal Delta kind。
- 流的正常消费结束、异常、取消或显式关闭均释放单次 HTTP Response；不自动重新发起请求。

### 2.6 响应、Native Data 与媒体

- 返回现有 LLMResponse / EmbeddingResponse，保留有序输出、工具参数原始字符串、推理、Usage、模型信息、finish_reason、拒答及支持的 Native Data。
- 不自动解析业务结构化输出，不将拒答、截断或工具调用本身视为 Provider 执行失败。
- 支持的协议数据使用已有 Native Data/ProviderItem 表示，保留同协议回放所需信息；不可兼容的原生载荷或文件引用应明确处理，不将厂商专属项伪装为本地工具。原生载荷应为 JSON-compatible 数据。
- URLSource、DataSource、ProviderSource 按协议可表达性转换；不解析 AssetSource。遇到未解析资产明确报告不支持，调用方提前准备。不增加解析注入钩子、不自行读取本地文件、对象存储或默认下载 URL。
- 跨 Provider 历史投影、拒答历史构建、媒体上传管理不在本阶段。
- 通过真实协议 fixture 验证现有 Models 对 reasoning 回放、Chat 多工具调用分组、拒答及 hosted items 等实际场景的表达能力；无法表达时记录证据、提出最小改动建议，不擅自修改 Phase 1。

### 2.7 Client 生命周期与错误

- 自有或外部注入 `httpx.AsyncClient`，复用连接池，允许配置连接、认证、headers、timeout 等；不为每次请求新建 Client。
- 提供异步关闭与上下文管理。Provider 关闭自有 Client，不关闭借用 Client；单次 Response/Stream 由调用负责释放。
- 保留 HTTPX 超时配置，区分网络 read timeout 与上层总执行时限。取消正常传播，不捕获为普通 ProviderError。
- 统一错误契约应能表达网络/超时、HTTP 或远端失败、响应协议错误、当前协议无法表达请求；保留适用的 provider_id、protocol、status、request_id、retryable 及原始异常链。具体类型层次保持简洁。
- 不默认重试、重连、Fallback 或切换模型；不得广泛捕获程序错误并伪装为网络错误。错误、日志及元数据不得泄漏凭证。

## 3. 明确不在本阶段

Provider Registry、Resolver/模型路由、负载均衡、自动重试调度、模型能力数据库、成本及预算管理、持久化 Recording、资产解析/文件管理、Core Operator 集成、Conversation History、跨 Provider 历史投影、其他厂商完整原生协议。

## 4. 验收标准

使用 HTTPX MockTransport 和离线 JSON/SSE fixtures 验证实际请求和响应，不依赖真实 API Key 或外部服务。测试聚焦真实行为而非实现内部结构。

| 验收项 | 最小要求 |
| --- | --- |
| 普通调用 | 首批三个 Adapter 的请求 path/headers/query/body 及 Response 正确；同 Provider 不同 model、Adapter 跨连接复用 |
| 公共字段与 Options | 通用/连接专属优先级、同级后者覆盖、浅层替换、model/input/tools 原生覆盖、不匹配项忽略、HTTP 配置独立、Request 不被修改 |
| 调用模式 | 四种方法与 streaming 提示组合；Options 中相反 stream 值仍由方法最终决定 |
| 协议映射 | 支持范围内的文本、工具、推理、结构化输出参数、多模态、Usage、Native Data；明确拒答与截断；未解析 AssetSource 与不可表达请求明确失败 |
| SSE 与 Streaming | 分块、多行 data、event/注释；Tool Arguments 累积、终态 Usage、拒答只落终态、唯一 Completed、缺失终态和远端错误 |
| 并发与资源 | 多次并发调用无状态污染；成功、失败、取消和显式关闭释放 Response；自有/借用 Client 所有权 |
| 错误 | 网络/超时/HTTP/协议错误可区分，保留适用信息及异常链，无隐式重试、凭证泄漏或取消吞没 |
| Embedding | 文本单条/批量、浮点与 Base64 等支持的表示、Usage、Options；不支持的多模态明确失败 |
| 依赖及隔离 | 依赖声明与锁文件通过 uv 管理；不引入厂商 SDK；顶层及 Models 导入不创建 Client/发起网络；Provider 可脱离 Core Runtime 使用 |

完成后按根目录 AGENTS.md 执行：

- `uv sync --all-packages`
- `uv run pytest packages/autoagent-agent/tests`
- `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests`
- `uv run pytest`
- `uv run ruff check .`
- `uv run ruff format --check packages/autoagent-agent`（另按根规范检查工作区；既有无关差异单独记录）
- `uv build --package autoagent-agent`

在 `docs/reports/REPORT-PHASE2-PROVIDERS.md` 记录实际交付、协议支持范围、验证结果、未验证风险和具体契约缺口。不要将未执行的测试写为通过。实现交付不等同于负责人验收。
