# Phase 2 — Provider 基础设计与需求（评审草案）

> 状态：待评审、待负责人确认。本文件用于设计讨论，不作为已批准的 Coding Agent 实施需求。
>
> 适用范围：`packages/autoagent-agent`。以当前 Phase 1 Models 为基础，参考 V2 Provider 实现，但不直接迁移其继承体系和复杂校验机制。

## 1. 目标

建立一套轻量、厂商中立、可扩展的模型调用基础设施，将 `LLMRequest` / `EmbeddingRequest` 转换为具体模型服务请求，并返回统一的响应及流式观测数据。

采用原生 `httpx` 进行 HTTP 调用，不依赖 OpenAI、Anthropic 等厂商 SDK 或 LiteLLM。通过可替换的 Protocol Adapter 支持不同 API 协议，避免每新增一个模型服务就重复实现网络调用及资源管理逻辑。

基本原则：

- Provider 是独立可用的基础设施，不依赖 Core Runtime、Host、Session 或 Harness。
- 保持代码简洁，优先复用 HTTPX 和现有 Models，不为潜在需求预设复杂抽象。
- 保留协议的实际能力，不因统一接口、实现便利或未经证实的模型限制而禁止合法用法。
- Models 只表达数据；Provider 负责模型调用；上层负责业务编排、模型选择与执行策略。

## 2. 基础架构

```text
调用者
  │ LLMRequest / EmbeddingRequest
  ▼
Provider Interface
  │
  ▼
HTTP Provider
  ├── Protocol Adapter：请求构建、响应及流式事件转换
  └── httpx.AsyncClient：HTTP 调用、连接池、超时、连接管理
  │
  ▼
Remote Model API
```

### 2.1 Provider Interface

Provider 表示一个配置完成的模型访问实例，具有确定的连接配置、身份和协议语义，可以调用该连接支持的多个模型。Model 不与 Provider 实例一一绑定。

分别提供 `LLMProvider` 与 `EmbeddingProvider`，不强制所有模型服务支持全部能力。

建议保留以下基本接口（示意，具体类型声明由评审后确定）：

```python
class LLMProvider(Protocol):
    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...
    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...
    async def aclose(self) -> None: ...


class EmbeddingProvider(Protocol):
    async def ainvoke(self, request: EmbeddingRequest) -> EmbeddingResponse: ...
    async def aclose(self) -> None: ...
```

允许用户直接实现 Provider Interface，例如本地推理或其他传输协议；不得强制所有 Provider 继承 HTTP 实现。

### 2.2 HTTP Provider

提供可复用的 HTTP Provider 实现，通过组合 Protocol Adapter 与 `httpx.AsyncClient` 完成调用。

主要职责：

- 管理连接配置、Client 的使用和资源释放。
- 执行普通 HTTP 请求及流式 HTTP 请求。
- 处理 HTTP 状态、连接异常、取消与超时。
- 将请求构建、响应解码及协议特有事件处理委托给 Adapter。

不新增独立的通用 Transport Interface；不构建多层 Provider 继承体系。LLM 与 Embedding 可复用必要的 HTTP 辅助逻辑，不强制共享复杂的基类。

### 2.3 Protocol Adapter

Protocol 是 API 的交互格式，与模型厂商、服务商和 HTTP 连接身份相互独立。例如同一 Chat Completions Adapter 可以用于官方服务、企业 Gateway 或兼容 API。

Adapter 负责：

- 将统一 Request 转换为协议请求，包括 endpoint、HTTP method、必要的 header、query 与 body。
- 将原始响应转换为统一 Response，包括内容、工具调用、推理、Usage 和 Native Data。
- 解释协议流式事件，并在必要时累积数据，构建最终完整 Response。
- 识别协议专有错误及无法表达的请求。
- 处理协议扩展参数及原生数据的兼容性。

Adapter 不直接拥有 HTTP Client，不执行网络请求，不管理重试或上层业务状态。每次调用的累积状态独立，允许并发复用 Adapter。

优先使用 HTTPX 已有类型或简单数据结构表达请求，不另造复杂的 HTTP 请求模型。认证凭证由连接配置或注入的 Client/认证机制提供，不来自 LLMRequest。

## 3. 主要功能要求

### 3.1 请求、响应与扩展参数

- 复用 Phase 1 Models，不另外定义一套通用请求/响应模型。
- 支持已有公共字段，包括 instructions、平铺有序 input、工具定义、推理设置、输出格式及多模态内容；各 Adapter 按其协议能力转换。
- `routing` 是上层提示，不发送给模型 API。
- `provider_options` 可以携带多个协议的扩展选项。当前 Provider 只使用匹配自身 protocol 与 provider_id（或通用 provider_id）的选项，不因其他协议的配置存在而拒绝请求。
- 不使用全局参数黑名单或静态模型能力数据库。协议能表达的参数应允许传递给服务端；无法表达的显式请求应报告明确错误，不静默丢弃或篡改其语义。
- 公共参数与扩展参数的冲突优先级、多个匹配选项的合并规则须在评审中明确。建议采用通用协议配置在前、连接专属配置在后，协议扩展参数优先于普通生成参数；认证、连接地址、传输控制和请求结构不受普通扩展参数随意覆盖。
- Provider 不主动修改调用者提供的 Request 或其嵌套数据。
- 保留工具参数原始字符串、输出顺序和可表达的 Native Data。不能无损转换的厂商专有项可使用已有 `LLMProviderItem`，不得伪装成可执行的本地工具调用。
- Provider 返回真实模型结果，包括拒答、截断、工具调用和 Usage；不自动调用 `LLMResponse.parse()`，不判断上层业务是否成功。

### 3.2 Streaming

保留 Phase 1 的 `LLMStreamDelta` / `LLMStreamItem` / `LLMStreamCompleted` 设计。

```text
HTTPX Response Stream
  → SSE Parser
  → Protocol Adapter（协议事件解释与必要的累积）
  → LLMStreamChunk
```

- SSE Parser 仅负责 SSE 帧解析，不包含 OpenAI 或其他厂商业务逻辑。正确处理任意网络分块、空行边界、多行 data、event 字段、注释/心跳及 UTF-8 数据。
- Chat Completions 等增量协议由 Adapter 累积必要内容；Responses 等提供完整终态的协议优先使用服务端最终 Response，避免重复构建结果。
- 成功结束的流必须且仅产生一个 `LLMStreamCompleted`，其 Response 为唯一权威结果，之后不再产生其他 Chunk。
- Delta 和 Item 用于过程观测；不要求每种协议都能提供同样数量或粒度的中间事件。
- 正常拒答或截断仍可形成终态 Response。网络中断、协议失败或缺失必要终态时，不得伪造正常 Completed。
- 保留终态 Usage（包括协议可能在文本结束之后返回的 Usage）。流式状态不得在不同调用间共享。
- 消费完成、异常、取消或显式关闭流时释放该次 HTTP Response；不自动重连、重放或重新调用模型。

建议由 `ainvoke()` 与 `astream()` 显式决定实际调用模式；现有 `LLMRequest.streaming` 作为上层调用方式提示。该字段与方法的关系需经评审确认。

### 3.3 Client 生命周期

- 使用 `httpx.AsyncClient`，复用连接池，不为每次模型调用新建 Client。
- 支持 Provider 自己创建 Client，也支持调用者传入已有 Client。
- Provider 仅关闭自身拥有的 Client；外部注入的 Client 保持调用者所有。单次流的 Response 无论 Client 归属均由该次调用负责释放。
- 支持异步资源释放，允许通过异步上下文管理器使用；具体初始化方式不预设复杂生命周期状态机。
- 使用 HTTPX 的连接、读取、写入、连接池超时等配置。读取超时不等同于整个模型任务的总执行时限。
- 允许配置连接地址、认证、Header 等必要信息，支持通过注入 Client 使用代理、自定义 transport 等 HTTPX 能力。
- 不将凭证写入 LLMRequest、响应元数据、错误详情或默认日志。

### 3.4 错误处理

提供轻量的统一 Provider 异常契约，能够区分网络/超时、HTTP 或远端错误、响应协议错误、请求无法表达等主要失败场景。

保留有用的原始错误信息、provider_id、protocol、HTTP status、request_id 以及可选的 retryable 提示；保留原始异常链。分类和字段数量以实际使用需求为准，不建立庞大的异常继承树。

- 不捕获并吞掉取消信号，不将程序缺陷统一伪装成网络失败。
- 不默认自动重试、Fallback 或切换模型；避免流式部分输出后隐式重复请求。
- 允许调用者依据错误信息自行决定重试策略。
- 正常模型拒答、截断、结构化内容不符合调用者期望，不等同于 Provider 执行失败。

### 3.5 多模态与 Native Data

基于现有 `URLSource`、`DataSource`、`AssetSource`、`ProviderSource` 实现协议所支持的转换。

- 对需要外部解析的 AssetSource，允许调用者注入解析能力；不在 Provider 内建立资源存储系统或默认下载任意 URL。
- Provider 文件引用及 Native Data 必须考虑原连接和协议身份；不可回放的数据应明确处理，避免错误地发送到其他连接。跨 Provider 历史投影不在本阶段实现。
- 优先使用 JSON-compatible 数据保存原生载荷，避免将 HTTPX 对象、连接或 SDK 对象放入可序列化的 Models。
- 无法映射的模态或厂商专属行为不要求本阶段全部支持；但已声明支持的能力必须正确转换，不得静默丢失数据。

## 4. Phase 2 交付范围

建议首批实现：

| 内容 | 范围 |
| --- | --- |
| 基础接口 | LLMProvider、EmbeddingProvider、必要错误类型 |
| HTTP 基础设施 | HTTPX Client、普通/流式请求、SSE 解析、资源释放 |
| LLM Adapter | OpenAI-compatible Chat Completions、OpenAI Responses |
| Embedding Adapter | OpenAI-compatible Embeddings 基本调用 |
| 测试 | 离线协议 fixture、HTTPX MockTransport、生命周期与异常测试 |

暂不实现：Provider Registry、动态模型路由、Fallback、负载均衡、自动重试调度、模型能力数据库、成本/预算管理、持久化 Recording、文件上传管理平台、Core Operator 集成、Conversation History 管理及其他厂商的完整原生协议适配。

如实际 Adapter 用例证明 Phase 1 Models 表达能力不足，应提交具体协议样例、缺失语义及最小修改建议，由负责人确认后修改；不得为实现方便擅自改变已有契约。

## 5. 验收要求

使用 HTTPX `MockTransport` 与离线 JSON/SSE fixtures 验证完整调用链；单元测试不依赖真实 API Key 或外部服务。

至少验证：

1. 普通及流式请求构建正确，响应可统一解码；覆盖文本、工具调用、推理、Usage、结构化输出设置及首批协议所支持的多模态形式。
2. 同一 Adapter 可被不同连接复用；同一 Provider 可调用多个模型；匹配的协议扩展选项正确应用，不泄漏其他协议选项、routing 或连接凭证。
3. Chat Completions 与 Responses 流式处理正确，包括分块、工具参数累积、终态 Usage、缺失终态、远端错误及成功流的唯一 Completed。
4. 非流式与流式对等输入能够获得语义一致的最终 Response；并发调用不存在流式状态污染。
5. HTTP 错误、连接异常、取消、提前关闭及 Client 所有权语义正确，不发生隐式重试或连接泄漏。
6. Embedding 请求与响应基本往返正确，返回结果不因传输表示而被无故改变。
7. 不引入厂商 SDK；`import autoagent.agent` 和 `import autoagent.agent.models` 保持轻量，不初始化连接或触发网络调用；依赖及锁文件通过 uv 管理。

按仓库 AGENTS.md 执行包级、隔离及相关工作区测试、Lint、Format 与 Build，记录实际结果及未验证风险。不要求为了形式完整增加机械式导入禁令或无实际价值的测试。

## 6. 评审重点

请 Review Agent 优先判断以下设计是否合理，而非直接细化全部内部类与方法：

- 通用 HTTP Provider + 可组合 Protocol Adapter 是否具有足够的复用性；哪些差异应留在 Adapter，哪些应留在 HTTP 调用层？
- Adapter 的 HTTP 请求描述、认证边界及扩展参数合并规则是否清晰？
- `ainvoke` / `astream` 与 `LLMRequest.streaming` 的关系，以及流式拒答的表达方式是否需要调整？
- 现有 Native Data、Refusal、Embedding 等 Models 是否足以支持首批实际协议，是否存在必须先修正的表达缺陷？
- Client 所有权、流结束与错误边界能否在不增加复杂状态机的情况下得到可靠保证？
- 首批协议范围是否适合验证架构，是否存在过度设计或遗漏的必要能力？

评审通过后再将确认的结论同步到 DESIGN、ROADMAP 和正式 Phase 2 需求。当前不预设最终目录、具体类名、内部辅助函数、完整协议参数映射或后续 Core 集成方案。
