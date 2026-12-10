# AutoAgent Agent — 当前设计

## 1. 文档定位与适用范围

本文档描述 `autoagent-agent` 包的当前目标架构与功能边界，按功能模块组织，而非按开发阶段罗列历史。已确认进入实现的模块写入具体契约，尚未进入设计阶段的部分明确标注为“待设计”或“待定义”，不提前假设未确认的细节。

开发里程碑与验收进度见 [ROADMAP.md](ROADMAP.md)，包级协作与代码组织规范见 [AGENTS.md](../AGENTS.md)。

## 2. 定位、目标与职责边界

### 2.1 定位与目标

`autoagent-agent` 是 `autoagent-next` 体系中的通用 Agent 基础设施包，提供构建 Agent 及 Agent 应用所需的核心抽象与可复用能力：

- **唯一工作区依赖为 `autoagent-core`**：不依赖任何宿主服务、Web 框架或特定产品外壳。
- **宿主无关、可多端复用**：同一套 Agent 能力可被独立客户端/CLI、独立 Agent 产品（如 Coding Agent）或中心化 Workflow 平台共同复用，宿主只需在外部接入各自的 Session 管理、持久化、队列和绑定关系。
- **轻重依赖隔离**：重型第三方 Provider SDK 通过 `optional-dependencies` 按需安装并懒加载，导入 `autoagent.agent` 本身不触发外部 SDK 初始化或网络连接。

### 2.2 当前纳入的功能范围（5 个部分）

1. **模型与多模态契约（`models`）**：与具体 SDK 解耦、厂商中立、精简可扩展的统一 LLM / Embedding / 多模态 / 流式 / 结构化输出数据模型。
2. **Provider 适配层（`providers`）**：统一调用与流式接口、错误分类与具体模型协议适配。
3. **工具与权限策略（`tools`）**：工具定义、参数解析、执行边界与权限策略（具体设计待确认）。
4. **Core 集成与 Agent 编排**：基于 `autoagent-core` 的能力组合与编排（具体范围待定义）。
5. **长对话历史与上下文工程**：长对话表示、视图管理、估算与压缩（具体范围待定义）。

> 说明：如本地文件系统工具、命令/进程执行、Workspace 管理、MCP、Skills、Plan、多 Agent 协作等扩展能力，现阶段暂不纳入当前设计范围，待上述核心能力稳定后再评估是否引入。

### 2.3 明确的非目标（宿主/产品层职责）

以下能力明确排除在 `autoagent-agent` 之外，由上层应用或平台自行实现：

- Session 生命周期管理（创建、列表、分页、重命名、Fork、单会话串行控制）
- 数据库/持久化存储（对话表、配置表、图片存储、Workspace/资源配置落库）
- 宿主侧消息队列（FIFO 排队、运行中插话、失败阻塞与恢复、重启清理）
- HTTP / WebSocket / SSE 服务路由及前端专用适配接口
- 多租户治理、凭证库/密钥管理及特定平台的动态工作流注册
- V2 风格的 `AgentRuntime` / `Host Extension` 强绑定继承体系

## 3. 模块组织与依赖原则

- **按职责清晰拆分子模块与文件**：不同功能域（`models`、`providers`、`tools`、后续的 Core 集成与上下文工程）各自维护独立目录和清晰文件边界，不把无关职责混入同一文件。
- **自然、清晰的依赖方向**：
  - 基础契约（`models`）可使用 Core 公开 JsonValue，不依赖 `providers`、`tools` 或上层编排。
  - `providers` 与 `tools` 聚焦各自职责，避免不必要的交叉引用。
  - 上层编排与上下文工程组合下层能力，不将宿主假设向下渗透。
- **务实约束而非机械禁令**：不设置硬性的 L1/L2/L3 机械导入禁令；依靠清晰的模块划分与代码审查维护结构整洁，确有合理特殊依赖时保持局部可控并显式说明。
- **克制的顶层导出**：`src/autoagent/agent/__init__.py` 保持简洁，不做全量 `import *`。

## 4. 模型与多模态契约（`models`）

本节为 agent-rebuild 的 Phase 1 当前设计，替代旧 Phase 1 模型方案。目标是最小、厂商中立的 LLM 数据表达协议，能够独立使用并直接作为当前已验收 Core 的 Operator 输入、输出及 Stream Chunk。先验证正常使用，不为假想需求建立抽象。

### 4.1 基础规则

- `Model(BaseModel)` 使用 `ConfigDict(extra="forbid", validate_default=True)`；普通可变 Pydantic 模型，不设置 frozen。
- 业务数据字段使用 Core 支持的标量、list、字符串键 dict、DTO 与判别联合。开放 JSON 数据复用 `from autoagent.core import JsonValue`；不在 DTO 字段使用 Any、tuple 或任意对象。普通函数注解不受此限制。
- 可变集合默认值使用 Field(default_factory=list/dict)。类型别名采用普通赋值（如 `LLMItem = Annotated[...]`），不使用 PEP 695 type 声明作为业务类型别名。
- 保留 Pydantic 原生类型、Literal 和按 type 的 Discriminated Union。取消非空约束、工具名唯一、输入输出角色限制、自定义 validator/serializer、递归防御性校验与异常包装。不检查工具参数 JSON、Base64/MIME、厂商选项或 Schema 的业务合法性。可信调用方遵守公开契约；外部不可信输入和协议语义在相应边界处理。
- 不重复实现 Core 数据所有权、冻结、序列化或恢复。Model 辅助属性与普通方法可保留；不使用 computed_field 等改变 DTO 记录的机制。直接边上传递 DTO，Context、外部请求及 User Event payload 仍遵循 Core 的 JSON 契约；Hook 当前获得只读字段视图，不假设其是原始 Model 或支持属性方法。
- 仅依赖已存在的 Core 公开能力，不修改 Core 来适配 Agent，不依赖待实现的 Recovery。兼容问题通过实际集成复现并报告。

### 4.2 基础内容（`content.py`）

以下各类继承 Model，type 是对应 Literal，native 在每个内容类型中均为 `dict[str, JsonValue] | None = None`。

| 类型 | type | 其他字段 |
| --- | --- | --- |
| TextContent | text | text: str |
| ImageContent | image | data: str, mime_type: str |
| AudioContent | audio | data: str, mime_type: str |
| VideoContent | video | data: str, mime_type: str |

LLMContent 为四者按 type 的 Annotated 判别联合。data 表示 Base64 字符串，Model 不解码或校验媒体内容。当前不定义 URL/Asset/Provider/File Source、FileContent、媒体细节、转录或时间裁切等附加模型；需要时增量扩展。声明内容类型不意味着所有 Provider 均支持对应输入输出。

### 4.3 平铺交互项（`items.py`）

LLMRole = Literal["system", "developer", "user", "assistant"]。以下各类继承 Model，type 使用对应 Literal 默认值，native 均为可选 JSON 字典（同 §4.2）。

| 类型 | type | 其他字段 |
| --- | --- | --- |
| LLMMessage | message | role: LLMRole, content: list[LLMContent] |
| LLMToolCall | tool_call | call_id: str, name: str, arguments: str |
| LLMToolResult | tool_result | call_id: str, name: str \| None = None, content: list[LLMContent] = [], is_error: bool = False |
| LLMReasoning | reasoning | text: str \| None = None |

表中 [] 表示 default_factory=list。LLMItem 为以上四类按 type 的 Annotated 判别联合，Request、Response、StreamItem 共用；不另设 LLMOutputItem，不检查排列顺序、角色、重复调用或非空。arguments 保留原始未解析字符串（允许无效 JSON），call_id 表达工具调用和结果关联。Reasoning 可只有 native，无可见文本。

删除 ToolOutput、structured_content、metadata、通用 item id、LLMProviderItem、独立 signature/encrypted_content/redacted/summary 字段。厂商专有推理数据由 native 携带，不为其添加通用结构或回放机制。当前不表达任意未知厂商 Item。

### 4.4 请求、响应与工具声明（`llm.py`）

以下为完整字段契约（集合默认值使用 default_factory）：

```python
class LLMToolDefinition(Model):
    name: str
    description: str | None = None
    parameters: dict[str, JsonValue]


class LLMRequest(Model):
    model: str
    input: list[LLMItem]
    instructions: str | None = None
    tools: list[LLMToolDefinition] = Field(default_factory=list)
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None
    output_schema: dict[str, JsonValue] | None = None
    provider_options: dict[str, JsonValue] = Field(default_factory=dict)


class LLMUsage(Model):
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None


class LLMResponse(Model):
    model: str
    output: list[LLMItem]
    finish_reason: str | None = None
    usage: LLMUsage | None = None
    native: dict[str, JsonValue] | None = None
```

instructions 独立于历史，Provider 决定协议映射。output_schema 仅表达 JSON Schema，不自动生成严格模式、不检查或转换 Schema。ToolDefinition 与实际工具对象无继承关系，不定义 strict。

明确删除 tool_choice、parallel_tool_calls、stop_sequences 三个通用字段（不同模型支持情况不同，可通过 provider_options 传递适用协议参数）。不定义 streaming（调用方式决定）、routing、独立 Reasoning/ToolChoice/OutputFormat/OutputOptions/ProviderOptions 配置模型。temperature、top_p、max_output_tokens 是可选表达，不保证所有模型支持，不做范围校验或组合限制。

provider_options 是一个普通 JSON 字典，Provider 解释并处理实际参数，不预设优先级、协议包装、白名单或自动转换。Response 不单独定义 refusal、provider_response_id、provider_metadata；必要原生信息可存 native。finish_reason 是开放可空字符串；Usage 不自动补算。

保留 LLMResponse.text（顺序拼接 Message 中 TextContent）、tool_calls（按顺序筛选 ToolCall）、reasoning（按顺序筛选 Reasoning）、media（按顺序筛选 Message 中非文本 Content）。后三者返回 list。parse[T](target_type: type[T]) -> T 直接调用 TypeAdapter(target_type).validate_json(self.text)，原始 Pydantic 错误自然传播，不另设异常类型，不预判空文本/拒答/finish_reason。

### 4.5 Native 与 Provider Options 的边界

native 是可选 JSON 字典，不是 LLMNativeData 模型。Content、Item、LLMResponse、EmbeddingResponse 各自可携带。附在具体 Item/Content 上的签名、密文及原始字段，随交互历史保留；响应级数据留在 Response。Models 不定义内部键、不识别协议、不校验签名、不决定何时回放。Provider 可记录来源协议与原始数据，实际协议编码、顺序和回放由后续 Provider 实现负责。Phase 1 只保证合法 JSON native 的数据往返，不保证任意厂商回放或跨 Provider 兼容。

provider_options 为 Request 的开放 JSON 字典；非通用参数（如 tool_choice、parallel_tool_calls、stop 对应的协议参数、reasoning）按实际 Provider 需要传入。Models 不负责过滤、解释或自动迁移。

### 4.6 流式数据（`streaming.py`）

```python
class LLMStreamDelta(Model):
    type: Literal["delta"] = "delta"
    item_key: str
    kind: str
    delta: str
    content_index: int | None = None


class LLMStreamItem(Model):
    type: Literal["item"] = "item"
    item_key: str
    item: LLMItem


class LLMStreamCompleted(Model):
    type: Literal["completed"] = "completed"
    response: LLMResponse


LLMStreamChunk = Annotated[
    LLMStreamDelta | LLMStreamItem | LLMStreamCompleted,
    Field(discriminator="type"),
]
```

Delta 表示增量，Item 表示完整交互项，Completed.response 表示最终权威结果。item_key 关联同一项，content_index 区分内容块，kind 为开放字符串（如 text、reasoning、tool_arguments）。不要求所有 Provider 产生相同过程事件；不在 Models 建立流式累积器、事件顺序校验或角色检查。

### 4.7 Embedding（`embedding.py`）

```python
class EmbeddingRequest(Model):
    model: str
    input: list[str]
    dimensions: int | None = None
    provider_options: dict[str, JsonValue] = Field(default_factory=dict)


class EmbeddingResponse(Model):
    model: str
    vectors: list[list[float]]
    usage: LLMUsage | None = None
    native: dict[str, JsonValue] | None = None
```

单条文本为长度 1 的 list；向量按输入顺序对应，由 Provider 负责协议结果排序。暂不定义多模态 Embedding、Base64 向量、EmbeddingItem/Input/Vector/Usage，不校验向量长度、数量或维度等业务规则。

### 4.8 组织与实际验证

models/ 保留 _base.py、content.py、items.py、llm.py、streaming.py、embedding.py、__init__.py。删除 tool.py 及已取消类型的导出，不保留兼容别名或旧实现。公开 Model/union 及必要类型别名由 models/__init__.py 导出，包顶层保持轻量。除 Core、Pydantic 外不新增依赖。

使用真实 Core ValueContract 验证模型与判别联合的 capture/materialize/serialize/deserialize；使用真实 Workflow 编译与 Invocation 执行验证直接传递 LLMRequest/LLMResponse 及工具结果，并用实际 StreamReducer 验证 LLMStreamChunk → LLMResponse。只需代表性正常场景；不要创建中间 DTO、JSON 转换层或为了测试重写 Core。具体交付要求见 [PHASE1.md](requirements/PHASE1.md)。

## 5. Provider 适配层（`providers`）

### 5.1 定位与范围

Provider 提供基于统一 Models 的异步模型调用能力。采用组合式方案：LLMProvider 是与执行方式无关的接口；HTTPLLMProvider 是使用 HTTPX AsyncClient 与协议 Adapter 的具体实现。非 HTTP、厂商 SDK、LiteLLM 或本地推理实现可直接满足 LLMProvider 接口，不必继承 HTTPLLMProvider。

区分四个概念：

- Connection：HTTPX AsyncClient 所持有的连接配置、认证及连接池，不新增 Connection 包装类。
- Adapter：模型服务实际暴露的协议及其请求/响应转换；协议不等同于模型厂商。
- Provider：统一模型调用能力。一个 HTTPLLMProvider 组合一个 Adapter 与一个 AsyncClient，可调用该协议下的多个模型；不同 Provider 可共享一个 AsyncClient 与认证/连接池，也可复用同一个无单次调用状态的 Adapter。
- Model：本次调用目标，由 LLMRequest.model 指定，不绑定在 Provider 实例上。

调用者选择 Provider 和 Adapter；不按模型名自动识别协议，不提供 Registry、Resolver、路由、Fallback、Retry、模型能力数据库或并发调度。Provider 不感知 Core Runtime、Workflow、Invocation、Session 等上层机制。

Phase 2.1 实现基础设施，用测试用 Adapter 验证执行链。Phase 2.2/2.3 暂定分别实现 Chat Completions 与 Responses，具体协议契约届时确定。Embedding Models 保留，但 Embedding Provider 暂缓；不接入厂商 SDK 或 LiteLLM。

### 5.2 统一调用接口（`base.py`）

```python
class LLMProvider(Protocol):
    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...
    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...
    async def aclose(self) -> None: ...
```

使用结构化类型协议，无 runtime_checkable、无必须继承的基类、无强制 provider_id/model/protocol/name 属性。不提供同步调用方法。astream 直接返回可异步迭代的流，不需要先 await。成功流以一个 LLMStreamCompleted 结束；Completed.response 为最终权威结果。调用方法决定普通/流式模式。

### 5.3 HTTP Provider 与最小 Adapter 契约（`http.py`）

Phase 2.1 的 Adapter 契约仅服务于当前 HTTP JSON/SSE 执行链，随真实协议需要增量调整。不是通用网络执行 DSL，不假设所有 LLMProvider 都使用 HTTP。

```python
@dataclass
class HTTPRequestSpec:
    method: str
    path: str
    body: dict[str, JsonValue]
    headers: dict[str, str] = field(default_factory=dict)
    query: dict[str, JsonValue] = field(default_factory=dict)


class LLMAdapter(Protocol):
    def build_request(
        self, request: LLMRequest, *, stream: bool
    ) -> HTTPRequestSpec: ...

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse: ...

    def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]: ...


class HTTPLLMProvider:
    def __init__(
        self,
        adapter: LLMAdapter,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        client: httpx.AsyncClient | None = None,
    ): ...

    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...
    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...
    async def aclose(self) -> None: ...
```

以上为最小公开契约。HTTPRequestSpec 为普通 dataclass，不需要 Pydantic、冻结或校验器；path 使用服务端相对 API 路径，query 传递 HTTPX 支持的普通查询值，不引入任意 JSON 到 URL 的自定义转换。使用 HTTPX 原生 URL 解析、请求参数、认证和连接管理；不编写 URL 拼接/规范化工具。Adapter 可保存稳定协议配置，但不得在实例上共享单次调用的可变状态，不持有 Client/凭证、不执行网络请求。传入原 Request 用于解析上下文（如响应未携带 model）；不增加上下文包装、统一 parse_error、provider_id 参数或强制传入响应 Header。后续真实协议如需扩展，以具体用例为依据。

HTTP Provider 不理解 Models 的业务字段，不处理 provider_options、native、JSON Schema 或具体厂商 SSE 事件。协议编码、provider_options 浅层合并（可覆盖通用编码字段，调用模式最终由方法决定）、原生数据回放、Usage、协议终态及必要的外部协议验证归 Adapter 负责。具体协议映射本阶段不实现。不要重复验证可信 Adapter 的内部输出、增加通用 Chunk 状态机或猜测模型能力。

### 5.4 HTTP Client 生命周期与连接复用

- 无 client 时，Provider 创建并拥有一个 AsyncClient：使用 base_url、headers 与 timeout 配置；api_key 为普通 Bearer 认证便捷参数，已有 Authorization header 优先。timeout=None 表示使用 HTTPX 默认配置；更特殊配置由外部 Client 提供。构造 Client 不发起网络请求。
- 传入 client 时直接借用其连接/认证/timeout 配置；上述连接构造参数仅用于内部创建路径，不合并、不修改外部 Client 的配置。协议 Header 和 Query 仅针对单次请求由 HTTPRequestSpec 提供，按 HTTPX 原生行为使用。避免两套复杂优先级或参数组合校验。
- Provider 支持异步上下文管理器；aclose 只关闭自己创建的 Client，借用 Client 由所有者关闭。一个 Provider 的关闭不得关闭其他 Provider 共享的借用 Client。
- 同一 Provider 可被同一异步运行环境中的多个调用并发使用；每次请求和 Stream 的中间状态独立。无 Provider 自建锁、全局并发限制、队列或连接池；调用者负责不在仍有调用运行时主动关闭共享 Client。

示例（Adapter 为后续协议实现）：

```python
async with httpx.AsyncClient(
    base_url=base_url,
    headers={"Authorization": f"Bearer {api_key}"},
) as client:
    gpt = HTTPLLMProvider(adapter=responses_adapter, client=client)
    claude = HTTPLLMProvider(adapter=messages_adapter, client=client)
    response = await gpt.ainvoke(request)
```

同一个 Gateway 若统一暴露 Chat Completions，则无需为各模型建立不同 Adapter。只有实际协议不同才组合不同 Provider；不需要额外的 Connection、Model 或 Adapter 管理对象。

### 5.5 调用执行与资源释放

普通调用：Adapter.build_request(stream=False) → HTTPX 执行 → 检查 HTTP 状态、读取 JSON 对象 → Adapter.parse_response → LLMResponse。流式调用：Adapter.build_request(stream=True) → HTTPX 流式响应 → 检查 HTTP 状态 → SSE Parser → Adapter.parse_stream → 直接 yield LLMStreamChunk。HTTP Provider 不聚合文本、Reasoning、ToolCall，不生成 Completed。

成功、异常、任务取消和流的显式关闭都应释放单次 HTTP Response 资源。优先采用 HTTPX async context manager / try-finally 及 Python async generator，不创建后台任务。astream 实际实现可显式 aclose；提前退出 async for 的调用者应使用 contextlib.aclosing 或显式关闭，单独 break 不承诺立即释放。取消正常传播；不把 CancelledError 或用户代码缺陷包装为 ProviderError。HTTP/SSE 边界检测到失败直接报错，不自动重试。协议 Adapter 负责检测其终态是否完整，不把截断的网络流伪造成成功。

### 5.6 SSE（`sse.py`）

```python
@dataclass
class SSEEvent:
    data: str
    event: str | None = None


async def iter_sse_events(
    chunks: AsyncIterator[bytes],
) -> AsyncIterator[SSEEvent]: ...
```

可复用旧分支 SSE Parser 的必要实现：增量 UTF-8 解码、任意网络分块、CR/LF/CRLF、空行事件边界、多行 data、event、注释/心跳及 EOF 处理。仅派发完整事件，不把 EOF 当作空行；不解析 JSON、[DONE] 或厂商事件。删除本阶段不需要的 id/retry、自动重连、Last-Event-ID 等机制。内部 Parser 类不是强制公开契约；不重写已有正确逻辑只为减少行数。

### 5.7 错误与安全边界（`errors.py`）

- ProviderError：统一基础异常。
- ProviderNetworkError：HTTP 网络连接或读取失败。
- ProviderTimeoutError(ProviderNetworkError)：HTTPX 超时。
- ProviderAPIError：HTTP 非成功状态或协议报告的远端 API 失败；提供可用 status_code、request_id 及必要安全信息。
- ProviderProtocolError：无效 JSON、SSE 解码、必要响应结构缺失等协议错误。

采用普通 Python 异常类，按需提供少量属性。仅捕获实际 HTTPX 网络/超时、JSON/UTF-8 等外部边界错误；Adapter 的程序错误自然传播。无 retryable、错误恢复策略、完整异常分类库或厂商通用错误解析器。不得将拒答、生成长度截断或合法 ToolCall 本身视为网络失败。

不主动记录凭证、完整请求/响应或带秘密的 URL；Provider 的 repr 不展示连接秘密。对外错误使用安全的固定说明与必要状态码/请求 ID，不无条件拼接远端错误正文、HTTPX 原始异常文本或带凭证的异常链。保留定位问题所需信息即可，不建立遍历所有 Header/URL 的通用秘密扫描及替换框架。

### 5.8 模块组织与 Core 集成

本阶段仅建立 providers/__init__.py、base.py、http.py、errors.py、sse.py；依赖增加 HTTPX，不引入第三方模型 SDK。实际协议开始实现时再建立 adapters/ 等目录，不提前生成空模块。顶层 autoagent.agent 与 models 不主动导入 Provider 实现、不创建 Client。

Provider 是普通 Python 外部依赖。使用闭包或绑定方法构造 Core Operator，直接传递 LLMRequest/LLMResponse/LLMStreamChunk。复用 Core StreamReducer，不增加 ProviderOperator、Runtime 桥接层或 Context 存储机制。实际 Core 验证使用 MockTransport 和测试用 Adapter，不需要真实 API Key。

Phase 2.1 实现与验收见 [PHASE2.1.md](requirements/PHASE2.1.md)。

## 6. 工具与权限策略（`tools`）

*状态：待设计（Phase 3）。*

待细化内容：
- 工具定义模型（`ToolDefinition`）与声明式注册（`@tool`）
- 参数解析、JSON Schema 校验与错误归一化
- `ToolSet` 集合边界与权限策略（`allow` / `ask` / `deny`）；具体执行与审批方式待设计

## 7. Core 集成与 Agent 编排

*状态：待定义（Phase 4）。Phase 1 起即使用当前 Core 进行业务数据集成验证。*

- 本节暂不定义具体接口与图结构，随前序阶段实际组合使用逐步确定，不等待全部 Recovery 功能完成。

## 8. 长对话历史与上下文工程

*状态：待定义（Phase 5）。*

- 本节暂不定义具体数据结构与压缩策略，待前序阶段完成后再设计。
