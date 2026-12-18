# AutoAgent Agent — 当前设计

## 1. 文档定位与适用范围

本文档描述 `autoagent-agent` 包的当前目标架构与功能边界，按功能模块组织，而非按开发阶段罗列历史。已确认进入实现的模块写入具体契约，尚未进入设计阶段的部分明确标注为“待设计”或“待定义”，不提前假设未确认的细节。

开发里程碑与验收进度见 [ROADMAP.md](ROADMAP.md)，包级协作与代码组织规范见 [AGENTS.md](../AGENTS.md)。

## 2. 定位、目标与职责边界

### 2.1 定位与目标

`autoagent-agent` 是 `autoagent-next` 体系中完整、宿主无关、可组合的 Agent SDK，既包含 Agent 基础设施，也包含构建 Agent Harness 所需的通用能力。不再独立规划 Harness 包；Core 负责通用 Workflow Runtime，Agent 负责 AI Agent 能力及其组合，Application / Product 负责具体产品与宿主。

- **唯一工作区依赖为 `autoagent-core`**：不依赖任何宿主服务、Web 框架或特定产品外壳。
- **宿主无关、可多端复用**：同一套 Agent 能力可被独立客户端/CLI、独立 Agent 产品（如 Coding Agent）或中心化 Workflow 平台共同复用，宿主只需在外部接入各自的 Session 管理、持久化、队列和绑定关系。
- **轻重依赖隔离**：重型第三方 Provider、协议 SDK 等通过 `optional-dependencies` 按需安装并懒加载，导入 `autoagent.agent` 本身不触发外部 SDK 初始化或网络连接。

### 2.2 完整功能范围（九个部分）

| 功能模块 | 职责 |
| --- | --- |
| Models (`models`) | 统一 LLM / Embedding / 多模态 / 流式 / 结构化输出契约 |
| Providers (`providers`) | 统一模型调用、传输及协议适配、错误处理 |
| Tools (`tools`) | 工具定义、参数解析与执行、ToolSet、函数式 Policy |
| Environment（暂缓独立模块） | 工具实际操作的工作目录、文件系统、进程等资源；当前由具体组件绑定 |
| Built-in Tools (`builtins`) | 文件、搜索、终端、网络、代码执行、任务等可复用预定义工具 |
| MCP (`mcp`) | MCP 客户端与能力接入，复用现有 Tools 和 Context |
| Skills (`skills`) | 技能发现、元数据、指令及资源按需加载 |
| Context Engineering (`context`) | 对话历史、Prompt/Request 构建、预算、压缩、工具输出、记忆与缓存策略 |
| Agent Orchestration (`orchestration`) | 基于 Core 组合 LLM、Tool、Policy、Context、审批、Agent Loop、Plan 与多 Agent 交互 |

此前五部分规划仅代表早期基础设施范围，现由上述九个功能域替代。Phase 4.1 FileTools 已验收，Phase 4.2 CommandTools 已独立验收，独立 Environment 暂缓；其他预定义工具按需增补，Phase 5 MCP Integration 已独立验收，Phase 6 Skills 已独立验收，Context Engineering 至 Orchestration 仍仅确定功能边界与方向。不预建空目录或未使用的抽象。实现顺序见 ROADMAP。

### 2.3 明确的非目标（宿主/产品层职责）

以下能力明确排除在 `autoagent-agent` 之外，由上层应用或平台自行实现：

- Session 生命周期管理（创建、列表、分页、重命名、Fork、单会话串行控制）
- 数据库/持久化存储（对话表、配置表、图片存储、Workspace/资源配置落库）
- 宿主侧消息队列（FIFO 排队、运行中插话、失败阻塞与恢复、重启清理）
- HTTP / WebSocket / SSE 服务路由及前端专用适配接口
- 多租户治理、凭证库/密钥管理及特定平台的动态工作流注册
- V2 风格的 `AgentRuntime` / `Host Extension` 强绑定继承体系

## 3. 模块组织与依赖原则

- **按职责清晰拆分子模块与文件**：九个功能域在同一 Agent Package 内按需建立子模块，目录名称参照 §2.2；不把无关职责混入同一文件，不预建空目录或强制统一抽象。
- **自然、清晰的依赖方向**：
  - 基础契约（`models`）使用 Pydantic 自身的数据模型与 JsonValue，不依赖 Core 的内部数据机制，也不依赖 `providers`、`tools` 或上层编排。
  - `providers` 与 `tools` 聚焦各自职责，避免不必要的交叉引用。
  - Built-in Tools 使用现有 Tool/FunctionTool/ToolSet 与必要的执行环境能力；MCP 工具实现现有 Tool Protocol，Skills 通过 Tools/Context 组合，不另建工具或执行体系。
  - Context Engineering 组织模型输入、历史与信息来源；Orchestration 通过 Core 组合这些能力，不将宿主假设向下渗透。
- **务实约束而非机械禁令**：不设置硬性的 L1/L2/L3 机械导入禁令；依靠清晰的模块划分与代码审查维护结构整洁，确有合理特殊依赖时保持局部可控并显式说明。
- **克制的顶层导出**：`src/autoagent/agent/__init__.py` 保持简洁，不做全量 `import *`。

## 4. 模型与多模态契约（`models`）

本节为 agent-rebuild 的 Phase 1 当前设计，替代旧 Phase 1 模型方案。目标是最小、厂商中立的 LLM 数据表达协议，能够独立使用并直接作为当前已验收 Core 的 Operator 输入、输出及 Stream Chunk。先验证正常使用，不为假想需求建立抽象。

### 4.1 基础规则

- `Model(BaseModel)` 使用 `ConfigDict(extra="forbid", validate_default=True)`；普通可变 Pydantic 模型，不设置 frozen。
- 业务 DTO 保持已确认的标量、list、字符串键 dict、DTO 与判别联合；开放 JSON 协议字段使用 `from pydantic import JsonValue`。这是 Agent 面向 LLM/HTTP 的业务数据选择，不是 Core 的运行时限制。Core 普通业务值可为任意原生 Python 对象；不因 Core 放宽类型而修改既有 DTO 的业务契约。
- 可变集合默认值使用 Field(default_factory=list/dict)。类型别名采用普通赋值（如 `LLMItem = Annotated[...]`），不使用 PEP 695 type 声明作为业务类型别名。
- 保留 Pydantic 原生类型、Literal 和按 type 的 Discriminated Union。取消非空约束、工具名唯一、输入输出角色限制、自定义 validator/serializer、递归防御性校验与异常包装。不检查工具参数 JSON、Base64/MIME、厂商选项或 Schema 的业务合法性。可信调用方遵守公开契约；外部不可信输入和协议语义在相应边界处理。
- 不恢复旧 Core ValueContract、递归冻结、隐式验证、复制或序列化层。Operator 输入/输出、Hook、Stream Chunk、Context 值、Event 与 Result 使用真实 Python/Pydantic 对象；Hook 可调用 DTO 属性、方法及 isinstance。按照简化 Core 的业务值所有权约定，已提交或发布的数据应只读使用，需要修改时由业务代码按实际需求构造新值；Retry 可能复用同一 Input。Context 为 live 顶层映射，OutputBinding 通过 ContextPatch 更新顶层键，不修改已发布子值。序列化发生在真正的 HTTP、存储或其他外部边界，不为 Workflow 内部传递而 dump/validate 或深拷贝。Agent 不自建 Codec 或恢复机制。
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

使用 Pydantic 原生 TypeAdapter / model_dump / model_validate 验证 DTO 与判别联合的 JSON 往返（仅外部序列化边界）；使用真实 Workflow 编译与 Invocation 执行验证原生 LLMRequest/LLMResponse 及工具结果直接传递，并验证 Hook 的真实 DTO 属性、类型及实际 StreamReducer 的 LLMStreamChunk → LLMResponse。只需代表性正常场景；不要创建中间 DTO、JSON 转换层或为了测试重写 Core。历史 Phase 1 交付要求见 [PHASE1.md](requirements/PHASE1.md)；合并简化 Core 后的类型与所有权迁移以本节及 AD-005 为准。

## 5. Provider 适配层（`providers`）

### 5.1 定位与范围

Provider 提供基于统一 Models 的异步模型调用能力。采用组合式方案：LLMProvider 是与执行方式无关的接口；HTTPLLMProvider 是使用 HTTPX AsyncClient 与协议 Adapter 的具体实现。非 HTTP、厂商 SDK、LiteLLM 或本地推理实现可直接满足 LLMProvider 接口，不必继承 HTTPLLMProvider。

区分四个概念：

- Connection：HTTPX AsyncClient 所持有的连接配置、认证及连接池，不新增 Connection 包装类。
- Adapter：模型服务实际暴露的协议及其请求/响应转换；协议不等同于模型厂商。
- Provider：统一模型调用能力。一个 HTTPLLMProvider 组合一个 Adapter 与一个 AsyncClient，可调用该协议下的多个模型；不同 Provider 可共享一个 AsyncClient 与认证/连接池，也可复用同一个无单次调用状态的 Adapter。
- Model：本次调用目标，由 LLMRequest.model 指定，不绑定在 Provider 实例上。

调用者选择 Provider 和 Adapter；不按模型名自动识别协议，不提供 Registry、Resolver、路由、Fallback、Retry、模型能力数据库或并发调度。Provider 不感知 Core Runtime、Workflow、Invocation、Session 等上层机制。

Phase 2.1 基础设施已验收。Phase 2.2 实现标准 Chat Completions 基础协议，Phase 2.3 实现标准 Responses 协议；具体模型、服务的协议变体与兼容扩展在实际接入时再设计。Embedding Models 保留，但 Embedding Provider 暂缓；不接入厂商 SDK 或 LiteLLM。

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

HTTP Provider 不理解 Models 的业务字段，不处理 provider_options、native、JSON Schema 或具体厂商 SSE 事件。协议编码、provider_options 浅层合并（可覆盖通用编码字段，调用模式最终由方法决定）、原生数据回放、Usage、协议终态及必要的外部协议验证归 Adapter 负责。具体协议映射按后续阶段逐步实现。不要重复验证可信 Adapter 的内部输出、增加通用 Chunk 状态机或猜测模型能力。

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

Phase 2.1 建立 providers/__init__.py、base.py、http.py、errors.py、sse.py；依赖增加 HTTPX，不引入第三方模型 SDK。Phase 2.2 新增 adapters/ 目录及首个实际协议 Adapter，不提前生成其他空模块。顶层 autoagent.agent 与 models 不主动导入 Provider 实现、不创建 Client。

Provider 是普通 Python 外部依赖。使用闭包或绑定方法构造 Core Operator，直接传递 LLMRequest/LLMResponse/LLMStreamChunk。复用 Core StreamReducer，不增加 ProviderOperator、Runtime 桥接层或 Context 存储机制。实际 Core 验证使用 MockTransport 和测试用 Adapter，不需要真实 API Key。

Phase 2.1 实现与验收见 [PHASE2.1.md](requirements/PHASE2.1.md)。

### 5.9 标准 Chat Completions Adapter（Phase 2.2）

#### 5.9.1 定位与范围

采用基础协议实现 + 按需扩展的方向（方案 C）。本阶段只实现标准 OpenAI Chat Completions 的必要子集，不保证所有 OpenAI 模型或兼容服务都能调用。协议正确性与具体模型能力、厂商兼容性分开。实际差异出现后再决定直接映射、局部继承、组合或独立 Adapter，不预先定义公共扩展点、BaseAdapter、CompatibilityConfig、ModelProfile、插件、模型名匹配或参数能力表。

新增 `providers/adapters/__init__.py` 和 `providers/adapters/chat_completions.py`，公开 `ChatCompletionsAdapter`。保持 Phase 2.1 LLMAdapter / HTTPLLMProvider 契约及 Phase 1 Models 不变。

```python
class ChatCompletionsAdapter:
    def __init__(self, *, path: str = "chat/completions") -> None: ...

    def build_request(
        self, request: LLMRequest, *, stream: bool
    ) -> HTTPRequestSpec: ...

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse: ...

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]: ...
```

使用 POST 相对路径；连接、认证及网络执行仍由 HTTPLLMProvider / AsyncClient 负责。Adapter 不持有 Client 或单次调用状态。只实现文本、图片输入、普通多轮消息、Function Tool Calling（含多工具及结果）、标准 Usage、JSON Schema 与 SSE。暂缓音视频、多 Choice、Hosted/Custom Tools、非标准 reasoning 字段、Thought Signature、加密推理、特殊 native 回放及非标准 Usage。Responses、Embedding Provider 和厂商 SDK 不在本阶段。

#### 5.9.2 Request 编码

| 统一字段 | Chat Completions JSON |
| --- | --- |
| model | model |
| instructions | 前置 system message |
| input | messages |
| tools | tools（type=function，function.name/description/parameters） |
| temperature | temperature |
| top_p | top_p |
| max_output_tokens | max_completion_tokens |
| output_schema | response_format（json_schema） |
| provider_options | 原生 JSON body 字段 |
| 调用方法 | stream |

None 的可选字段和空 tools 不发送。Function Tool 的参数 Schema 原样传递；output_schema 映射为 {"type":"json_schema","json_schema":{"name":"response","schema":...}}，不默认启用 strict、不自动重写 Schema、不解析业务输出。流式请求默认请求标准 stream_options.include_usage=true，调用者可覆盖该对象；不要求每次响应都包含 Usage。

provider_options 浅层覆盖普通协议字段，允许原生 messages/tools/response_format 等直接覆盖；已覆盖的字段无需先执行对应统一字段编码。stream 最后由调用方法设置。不要修改输入 DTO 或其嵌套对象。原生选项仅进入 JSON body，不转换 SDK 特有参数，不根据模型猜测字段别名、过滤或修复参数。例如需要 max_tokens 的服务由调用者使用 provider_options 且不设置 max_output_tokens；本阶段不维护兼容性规则。

#### 5.9.3 Messages 与 Items

按输入顺序转换。system/developer/user/assistant 保留 role；instructions 前置 system。文本内容按实际顺序编码；用户图片使用 data:<mime_type>;base64,<data> 形式的 image_url，直接使用已有 data，不下载或处理媒体。工具结果为 role=tool、tool_call_id 与文本 content；不把 is_error 编造成非标准协议字段。

连续属于一个生成轮次的 Assistant Message 和 LLMToolCall 合并为一条 assistant message（tool_calls 为 function 类型，原始 arguments 字符串不解析）。仅工具调用可使用 content=null。连续 ToolCall 可组成无文本的 assistant message。遇到非 assistant/ToolCall Item 或新的 Assistant Message 时结束当前分组；保留连续独立 assistant 消息，不按同 role 全局合并。解码统一使用 Message（有文本时）后接 ToolCall 的顺序，下一次请求可自然恢复通常的工具调用历史。不增加 group_id、合成 Message ID 或 Native 分组机制。对不能由标准子集表达的非工具结果输入（如 LLMReasoning 输入、音视频 Message）保持原明确错误契约，不限制 Models 本身，调用者仍可通过原生 messages 覆盖。Phase 4.1 增量：标准 role=tool 仅支持文本，LLMToolResult 含非文本内容时保留原 TextContent 顺序并附加明确的文本错误，告知模型哪些多模态内容无法传输；纯非文本结果也生成错误文本。保留 tool_call_id、消息顺序及原始 DTO/is_error，不因非文本工具结果本身抛 ProviderProtocolError，不伪造 user Message、不传 Base64 文本、不新增模式。此为通用 Adapter 行为，不针对 FileTools 特判；其他协议错误不变。

#### 5.9.4 Response

标准单 Choice 响应解码为 LLMResponse。保留模型名称、文本内容、Function ToolCall 的 id/name/arguments 原始字符串，以及 finish_reason 原始字符串；不建立枚举归一化或按模型能力判断。有效截断/拒答不是执行错误。可见 refusal 文本作为普通 assistant TextContent，并在 native 保存原始 refusal 信息，不增加独立 Refusal DTO。仅工具调用时不要求生成空 Message。多 Choice 不合并，明确报告不支持；其他不能正确表达的标准协议内容按实际边界报告，不假装支持。

Usage 映射 prompt_tokens → input_tokens、completion_tokens → output_tokens、total_tokens → total_tokens、completion_tokens_details.reasoning_tokens → reasoning_tokens、prompt_tokens_details.cached_tokens → cache_read_tokens。缺失值保持 None，不推算、不填零，cache_write_tokens 暂无标准来源。native 可保留响应 id、原始 Usage 和必要拒答元数据，不规定通用 native envelope，不回放特殊厂商数据，不保存完整原始响应作为第二份历史。响应 model 优先使用服务端字段；缺失时允许按有效请求 model 补充。

#### 5.9.5 Streaming

标准 SSE data JSON 由 Adapter 解析；[DONE] 属于协议终态，SSE Parser 保持不变。单次 parse_stream 局部累积文本、refusal、按 index 区分的 Function ToolCall（id、name、arguments 增量）、model、finish_reason 和 usage。工具参数按片段原样拼接，不解析。正常 usage-only chunk 可以在 finish_reason 后到达且 choices 为空。处理标准远端 error 事件/载荷，JSON 或必要结构无法解析时报告 ProviderProtocolError，远端 API 失败报告 ProviderAPIError，不直接泄漏原始错误正文。

收到文本与工具参数增量时产出 LLMStreamDelta（kind 为 text 或 tool_arguments，item_key 在本次流内稳定且与最终 Item 对应）；拒答文本可作为 text 增量。对应完整 Item 可在最终聚合后统一产出 LLMStreamItem，不要求提前构建状态机。普通和流式尽量复用 Message/Usage 解码；最终 Completed.response 为完整权威结果，包含末尾 Usage。标准成功流须有生成终态及 [DONE]，只产生一个 LLMStreamCompleted 并结束；缺失必要终态或网络中断不伪造成功。不添加兼容 EOF、特殊厂商事件、通用 Accumulator/Decoder 或重复检查可信内部对象的机制。

#### 5.9.6 验证

用标准协议 JSON/SSE fixtures、HTTPX MockTransport 验证请求编码、普通响应、交叉多工具增量、末尾 Usage、工具结果回传与真实 Core Workflow 普通/流式多轮组合。保持原有 Provider 生命周期与错误语义，不为协议实现修改 Core/Models 或引入依赖。真实 API smoke test 仅在凭证和环境可用时执行并记录，不要求多个模型兼容性测试。具体需求见 [PHASE2.2.md](requirements/PHASE2.2.md)。

### 5.10 标准 Responses Adapter（Phase 2.3）

延续 AD-003，新增 `providers/adapters/responses.py`，由 adapters/__init__.py 公开 `ResponsesAdapter(*, path="responses")`，遵循现有 LLMAdapter 三个方法。使用 HTTPX POST JSON/SSE，不持有 Client 或单次调用状态，不修改 ChatCompletionsAdapter、Models、Provider 基础设施和 Core。标准必要子集：文本、user 图片、Function Tool Calling、标准 Reasoning Item 往返、Usage、JSON Schema、Streaming。不覆盖所有模型或兼容服务。

- Request：model/input/instructions/tools/temperature/top_p/max_output_tokens 直接映射；Function Tool 采用平铺结构；output_schema 映射 text.format.json_schema（type=json_schema、name=response、schema 原样传递），不自动改写 Schema、不启用 strict。Function Tool 显式 strict=false，避免服务端默认严格参数模式改变普通 Schema 语义。provider_options 浅层覆盖，原生 input/tools/text 覆盖时跳过对应通用转换，stream 由调用方法决定。不自动添加 store、include、reasoning、previous_response_id、conversation 或其他服务端会话配置。
- Items：保持输入输出原始顺序，message/function_call/function_call_output/reasoning 分别对应 LLMMessage/LLMToolCall/LLMToolResult/LLMReasoning，无需 Chat Assistant 分组。图片用 input_image data URL；工具参数原始字符串不解析，工具结果的 call_id 与原生 item id 分离。Phase 4.1 增量：纯 TextContent 保持既有字符串 output；含 ImageContent 时 function_call_output.output 使用按原顺序的内容数组（input_text、input_image；data:<mime_type>;base64,<data>、detail=auto），支持纯图片和混合结果。音频/视频仍明确报 ProviderProtocolError，不伪造消息、不修改 DTO。此为所有工具的通用编码能力，详见 [PHASE4.1.md](requirements/PHASE4.1.md) §8。
- Native：标准 Responses reasoning 是原生协议 Item，不是厂商兼容扩展。完整原始 reasoning item 保存在 LLMReasoning.native（协议标识 openai.responses 与 data 字典），同协议历史按原样回传，保留 id、summary、encrypted_content 等，不伪造加密数据或 reasoning item。可见 summary 转成 text（没有则 None）。Message/ToolCall 仅保留实际回放所需的原生 id/status、标准 message phase 等字段；正常 DTO 的 text/name/arguments/call_id 权威，不被旧 native 覆盖。拒答转为可见 TextContent，必要时保留原生类型以正确回放。无通用 native 框架、连接身份检查或跨协议历史转换。
- Response：直接按 output 顺序解码。completed 有 Function ToolCall → tool_calls，否则 stop；incomplete 按 reason 映射 max_output_tokens→length、content_filter→content_filter、未知原因原值（缺失则 incomplete），保留可表达的部分结果及原始 status/incomplete_details。failed/cancelled 或远端 error 为 ProviderAPIError；普通非终态响应不视为成功，不实现后台轮询。标准 Usage 直接映射，缺失保持 None。
- Streaming：按标准事件输出文本、拒答、推理 summary、工具参数 Delta 与 output_item.done 的完整 Item；item_key 使用协议 item_id，内容索引保持对应。response.completed / response.incomplete 的完整 response 为最终权威结果，复用 parse_response，不从 delta 重建完整 Response，不要求 [DONE]；如果终态前缺失某些 Item done 事件，可从最终 output 补发未产生的 Item，不重复发已发 Item。response.failed/error 或截断无终态不伪造 Completed。保留最终 reasoning 数据，不使用可能不完整的 output_item.added 原生数据作历史。
- 具体验收与原生字段映射见 [PHASE2.3.md](requirements/PHASE2.3.md)。后续根据真实需求另行设计厂商差异、服务端会话及高级工具。

## 6. 工具与权限策略（`tools`）

### 6.1 职责与阶段划分

Tools 提供独立的工具定义与执行能力，不绑定特定 Provider、模型、Core Runtime 或 Agent 编排。复用 Phase 1 的 LLMToolDefinition、LLMToolCall、LLMToolResult 与 LLMContent，不新增同义 DTO。

- Phase 3.1：Tool Protocol、FunctionTool 与 @tool，函数参数 Schema、解析校验、执行、结果转换。
- Phase 3.2：ToolSet，纯工具集合、动态添加/移除/查找、定义列表、分组与组合；同名工具禁止重复添加，执行时查找当前集合。
- Phase 3.3：Tool Policy，工具绑定多个同步/异步权限函数，基于有效 Args、Operations、外部 Context 判断（allow/ask/deny），合并匹配结果及 Default Policy 回退；审批、挂起、执行调度由上层 Workflow 编排。

Tool 持有执行能力与可选的权限绑定，Policy 只负责决策，ToolSet 只负责集合管理。ainvoke 不隐式执行权限判断；权限入口独立。保持取消 PreparedToolCall、prepare/execute_prepared、check_permission 与 ToolContext 的决定；通过 parse_arguments 复用既有参数解析。外部资源优先由闭包、绑定方法提供，权限判断可接收调用方的外部 Context；不引入上下文注入框架。

### 6.2 Tool Protocol（Phase 3.1 基础，Phase 3.3 扩展）

```python
class Tool(Protocol):
    @property
    def definition(self) -> LLMToolDefinition: ...

    policies: list[ToolPolicy]
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...
```

结构化协议，无强制继承、runtime_checkable 或同步执行接口。Phase 3.3 新增 policies、operation_resolver、parse_arguments（见 §6.8），已有自定义 Tool 实现按新协议迁移；无权限时提供空 policies、None resolver。调用者负责选择正确工具；不在单个 Tool 内实现名称路由、集合管理或权限执行。未来其他工具类型可直接实现 Protocol，不依赖 FunctionTool。

### 6.3 FunctionTool 与声明

```python
class FunctionTool:
    def __init__(
        self,
        function: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        policies: Iterable[ToolPolicy] = (),
        operation_resolver: OperationResolver | None = None,
    ) -> None: ...

    @property
    def definition(self) -> LLMToolDefinition: ...

    policies: list[ToolPolicy]
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...


def tool(function: Callable[..., Any]) -> FunctionTool: ...
```

FunctionTool 接收普通同步/异步 Python 函数（含绑定方法、闭包）。@tool 是 FunctionTool(function) 的便捷写法，产生 Tool 对象，不维护第二套实现。名称默认函数名，描述默认 inspect.getdoc(function)，显式 name/description 优先；无 Docstring 时描述为 None。构造时获取签名与解析后的类型注解，建立一次参数模型与 LLMToolDefinition；调用时复用，不重复生成 Schema。函数签名/注解无法表达或 Schema 生成失败在构造期直接报错，不创建无效 Tool。

参数支持普通位置或关键字参数及 keyword-only 参数、无参数函数、默认值、无注解参数（Any）、基础类型、list/dict、Optional/Union、Literal/Enum、Pydantic Model 等可由 Pydantic 表达的常用注解。暂缓 positional-only、*args、**kwargs；不自动转换复杂签名，不要求覆盖任意 Python callable。使用 inspect.signature、typing.get_type_hints 与 Pydantic create_model 等标准机制，不自建类型系统、Docstring 参数解析器或 Schema 生成器。参数 JSON Schema 直接取参数模型生成的 Schema，不执行厂商特定 strict 转换。

### 6.4 调用与参数边界

ainvoke 调用 parse_arguments 完成 JSON 参数解析 → 参数模型校验 → 取实际 Python kwargs，再执行函数并转换结果。parse_arguments 同时供权限入口使用，解析失败直接抛出原生异常；ainvoke 保持 §6.5 的错误结果语义。不暴露任何中间准备对象。

arguments 是原始 JSON 字符串，解析结果须为 JSON Object（无参函数使用 {}）。使用 Pydantic 正常类型转换及默认值，拒绝未知参数（extra="forbid"），不静默忽略 LLM 提供的额外字段。使用校验后的实际字段值调用 function(**kwargs)，保留嵌套 Pydantic Model/Enum 等 Python 类型，不用 model_dump 把参数再转换为普通字典。单次 parse_arguments 不重复校验或自行实现类型转换、默认值机制；权限判断与 ainvoke 可分别解析一次，不缓存有效参数，不为动态默认值等非确定性解析增加特殊一致性机制。

同步函数在当前执行线程直接调用，异步函数 await；不默认使用线程池、不创建任务、不实现并发控制、Retry 或 Timeout。调用状态与参数模型实例为单次调用局部状态，不缓存跨调用参数。函数的外部副作用与自身并发安全由实现者负责。

### 6.5 结果转换与错误

统一返回 LLMToolResult，call_id/name 沿用本次 LLMToolCall，成功 is_error=False。

| Python 返回值 | content |
| --- | --- |
| str | 单个 TextContent，原字符串 |
| int/float/bool/None | 单个 TextContent，JSON 文本 |
| 普通 list/dict（JSON 可表达） | 单个 TextContent，JSON 文本 |
| Pydantic Model | 单个 TextContent，Pydantic JSON 序列化 |
| 单个 LLMContent | 单元素列表 |
| 非空 list[LLMContent] | 按顺序直接使用 |

空 list 默认按普通 JSON 列表处理（文本 "[]"）；混合内容对象与普通 JSON 值的列表不作为多模态内容列表支持。无需通用序列化框架、递归类型系统、结果映射器或 ToolOutput。结果中已有 Content.native 保留。不可正常 JSON 表达或本阶段不支持的返回值作为工具错误；不使用 default=str 静默掩盖不支持的数据。工具的多模态结果能否提交给特定 Provider 由 Adapter 协议支持范围决定，Tool 不过滤图片等合法 LLMContent。

无效 JSON、非 Object、参数校验失败、普通函数执行异常（Exception）、结果转换失败返回 is_error=True 的 LLMToolResult，保留 call_id/name，content 提供可读错误文本以便 LLM 修正或处理。不返回 traceback，不新增专用 ToolError 类型或通用错误包装框架。开发者应确保工具公开的异常文本适合交给模型；不预建秘密扫描机制。CancelledError、KeyboardInterrupt、SystemExit 等 BaseException 正常传播，不将取消伪装成工具结果；构造期错误直接抛出。工具执行异常转为结果是面向 LLM 的执行语义，不代表错误已被上层重试或处理。

### 6.6 模块与集成

Phase 3.1 历史交付仅新增 tools/__init__.py、base.py、function.py，公开 Tool、FunctionTool、tool。复用现有 Pydantic 与 Models，不增加依赖，不修改 Core 或 Provider。直接将 tool.ainvoke 作为 Core Operator 的执行函数，定义通过 tool.definition 放入 LLMRequest.tools。使用真实 Core Workflow 验证 LLMToolCall → Tool → LLMToolResult 及 Provider 多轮调用；不实现 ReAct Agent、ToolSet、Policy、MCP 或审批流程。详见 [PHASE3.1.md](requirements/PHASE3.1.md)。

### 6.7 ToolSet（Phase 3.2）

ToolSet 为独立、可变的工具集合，持有 Tool 实例，底层使用普通 dict[str, Tool]；不执行工具、不判断权限、不负责调度或生成错误 ToolResult。支持所有满足 Tool Protocol 的实现，不要求继承 FunctionTool。

```python
class ToolSet:
    def __init__(self, tools: Iterable[Tool] = ()) -> None: ...

    def add(self, tool: Tool) -> None: ...
    def remove(self, name: str) -> None: ...
    def get(self, name: str) -> Tool | None: ...

    @property
    def definitions(self) -> list[LLMToolDefinition]: ...

    def __iter__(self) -> Iterator[Tool]: ...
    def __len__(self) -> int: ...
```

- 工具名称取 tool.definition.name，按原字符串精确匹配，不进行名称改写、命名空间转换或额外名称校验。注册期间名称保持稳定，由工具开发者遵守，不冻结定义或增加运行时一致性检查。
- 构造与 add 使用相同注册语义：同一个集合内名称重复直接抛 ValueError，即使是同一 Tool 实例也不允许重复添加；拒绝时不覆盖原工具。不同集合可以拥有同名工具，只有组合进入同一集合时才检查冲突。
- remove 按名称删除，缺失名称抛 KeyError；get 缺失名称返回 None。需要替换工具时，由调用者显式 remove 后 add；不增加 replace/upsert。
- 迭代返回实际 Tool 实例，顺序为注册顺序；len 返回当前工具数量。definitions 每次从当前集合按注册顺序生成新的 list[LLMToolDefinition]，直接使用 tool.definition，不重新生成 Schema、深拷贝定义或维护第二份索引。已返回的列表不随集合成员变化而增删；其定义对象仍为原生引用。
- 工具分组以独立 ToolSet 表达，组合通过 Iterable[Tool]、Python 展开语法或 itertools.chain 完成。例如 ToolSet([*filesystem_tools, *terminal_tools])。组合得到成员关系独立的新 ToolSet，复用 Tool 实例；不是对子集合的动态绑定。组合时同名冲突同样抛 ValueError。不新增 ToolGroup、嵌套组树、group_id、namespace、组合 DSL 或专用 merge API。
- 动态修改立即影响随后对当前 ToolSet 的 get/definitions/迭代访问。LLMRequest.tools 反映构建请求时的定义列表；LLM 返回 ToolCall 后，调用方按 call.name 从执行时的当前集合查找，不冻结之前的集合，不保证曾经提供的工具仍可执行。缺失工具由上层处理；已获取的 Tool 引用不因从集合移除而失效，也不取消在途执行。基础集合不提供跨线程并发保证、锁、版本、事件、审批或快照管理。
- ToolSet、Tool 实例、函数、Provider 等是运行时资源，不要求直接序列化；后续恢复由外部按业务需要重新绑定。需要保存的调用、结果、定义或工具标识使用已有可序列化 DTO 或明确的业务数据；正常执行不为 Recovery 做额外编码。Phase 3.2 不新增 Codec 或持久化协议。

```python
filesystem_tools = ToolSet([read_file, write_file])
search_tools = ToolSet([search_web])
tools = ToolSet([*filesystem_tools, *search_tools])

request = LLMRequest(model="demo", input=messages, tools=tools.definitions)

# Lookup the current collection when handling a model-emitted call.
selected = tools.get(call.name)
if selected is not None:
    result = await selected.ainvoke(call)
```

实现仅新增 tools/toolset.py 与更新 tools/__init__.py 的公开导出。使用真实 Core Workflow + 已有 Provider 验证定义列表、动态集合变化与执行时查找；ToolSet 通过闭包/绑定资源提供，不作为恢复数据。参见 [PHASE3.2.md](requirements/PHASE3.2.md)。

### 6.8 Tool Policy（Phase 3.3）

仅提供函数式权限判断，保留旧版工具绑定、有效参数、业务 Operation、外部 Context、多个权限组合与 Default Policy 的能力，不实现声明式规则引擎。独立于 Core 执行接口及 Provider 协议。

#### 6.8.1 数据类型与函数契约

```python
ToolAction = Literal["allow", "ask", "deny"]


class ToolDecision(Model):
    action: ToolAction
    reason: str | None = None


class ToolOperation(Model):
    action: str
    resource: str | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


@dataclass
class PolicyContext:
    tool: LLMToolDefinition
    args: dict[str, Any]
    operations: list[ToolOperation]
    context: Mapping[str, Any]


PolicyResult = ToolDecision | None
ToolPolicy = Callable[[PolicyContext], PolicyResult | Awaitable[PolicyResult]]
OperationResolver = Callable[
    [dict[str, Any], Mapping[str, Any]],
    list[ToolOperation] | Awaitable[list[ToolOperation]],
]
```

ToolDecision 与 ToolOperation 使用已有 Model/Pydantic JsonValue；不附加 action/resource 业务枚举、非空限制或自定义校验。PolicyContext 是单次判断的原生临时 dataclass，tool 是原 LLMToolDefinition，args 是 parse_arguments 返回的原生 kwargs（包括嵌套 Model、Enum、有效默认值），operations 是整个 Operation 列表，context 是调用方给出的原生 Mapping（未提供则空 dict）。不进行 JSON 投影、冻结、深拷贝或内部序列化。Resolver 与 Policy 将输入当作只读数据使用，业务资源可由闭包/绑定方法提供。ToolOperation 不要求框架解释其 action 或 resource；无 Resolver 或返回空列表时仍可根据其他字段判断。

#### 6.8.2 绑定与参数解析

Tool Protocol 和 FunctionTool 的扩展见 §6.2–6.4。FunctionTool 构造时对 policies Iterable 做一次 list 构造，每个 Tool 持有独立列表，复用其中的实际函数对象；可追加、移除、替换整个列表，operation_resolver 可替换或置 None。@tool 保留已有直接装饰形式，产生 FunctionTool 后通过属性绑定权限；有构造选项时直接使用 FunctionTool，不扩展参数化装饰器。ToolSet 不增加权限注册/组合接口，多个工具直接共享同一个 Policy 函数。

parse_arguments(call) 提取并复用当前 FunctionTool JSON Object 解析、Pydantic 校验和真实 kwargs 获取逻辑。JSON 语法、非 Object 与参数校验错误按原生 ValueError（含 JSONDecodeError、ValidationError）等传播，不执行工具。ainvoke 在参数解析边界把这些错误转换为原有可读 is_error=True ToolResult；保留之前正常执行、返回值转换、异常及取消语义。不要为权限阶段引入额外参数模型、schema 校验或动态默认值处理。两次解析的一致性由开发者及实际执行逻辑保证；权限参数不自动成为执行参数。

#### 6.8.3 独立权限判断与默认回退

```python
async def evaluate_tool_policy(
    tool: Tool,
    call: LLMToolCall,
    *,
    context: Mapping[str, Any] | None = None,
    default_policy: ToolPolicy | None = None,
) -> ToolDecision: ...
```

- 无绑定 Policy 且未提供 Default Policy 时直接返回 ToolDecision(action="allow")，不解析参数、不调用 Resolver；正常 ainvoke 仍校验外部参数。这是显式未配置权限判断的 SDK 语义，不是对任意工具的安全保证。
- 其他情况：parse_arguments 一次，构建外部 context（None 时为空字典）；可选 Resolver 调用一次，直接调用同步函数、await 异步结果。构建一次 PolicyContext；所有绑定 Policy 与可能调用的 Default Policy 共享这一判断输入，整个 operations 列表一次性传给每个函数，不按 Operation 重复执行。
- 按绑定顺序串行调用全部 Policy，支持同步返回和 Awaitable，不因前面已有决定而跳过后续 Policy；不创建 Task 或并发调度。None 表示未匹配，不是第四种决策。对所有非 None 决策按 deny > ask > allow 合并，与绑定顺序无关（reason 的顺序除外）。最高优先级决定的非空 reason 按绑定顺序用 "; " 连接；无原因时为 None，不合并低优先级原因。
- 仅当所有绑定 Policy 返回 None 或没有绑定时，调用提供的 Default Policy 一次。Default Policy 使用相同的 PolicyContext 和同步/异步机制，但必须返回明确 ToolDecision；若返回 None，直接抛 ValueError，不把未匹配误当作 Allow。未提供 Default Policy 时最终回退 Allow。Default Policy 不参与普通决策的优先级竞争。
- 参数解析、Resolver、Policy、Default Policy 的异常正常传播，不吞掉、不转换为 Allow 或未匹配、不自动构造工具错误结果；取消正常传播。除 Default Policy 不允许 None 的必要契约外，信任开发者遵守函数返回类型，不重复校验、转换结果。调用方负责处理未知工具与权限判断异常，不在 evaluator 执行工具。
- 每次新判断读取当前工具绑定及外部 Context，不维持历史版本、冻结列表、锁或并发修改保障；开发者不应在同一次在途判断期间修改其依赖的权限列表或判断数据。动态修改在随后判断中生效。执行阶段仍由调用方选择已授权的实际 Tool；审批期间工具、参数或权限变化导致的授权关联由上层编排解决，不自动将旧授权应用到新工具。

#### 6.8.4 使用方式与职责边界

```python
def resolve_write(args, context):
    return [
        ToolOperation(
            action="file.write",
            resource=args["path"],
        )
    ]


def filesystem_policy(ctx: PolicyContext) -> ToolDecision | None:
    if any(op.action == "file.write" for op in ctx.operations):
        return ToolDecision(action="ask", reason="File modification")
    return None


def default_policy(ctx: PolicyContext) -> ToolDecision:
    return ToolDecision(action="ask", reason="No explicit permission matched")


write_tool = FunctionTool(
    write_file,
    policies=[filesystem_policy],
    operation_resolver=resolve_write,
)
tools = ToolSet([write_tool])
selected = tools.get(call.name)
if selected is not None:
    decision = await evaluate_tool_policy(
        selected,
        call,
        context={"workspace": "/project", "role": "developer"},
        default_policy=default_policy,
    )
    if decision.action == "allow":
        result = await selected.ainvoke(call)
    # ask / deny are handled by the caller.
```

上述 Operation 仅示意业务意图，不构成资源安全隔离；真实工具需确保权限依据与实际操作一致。Policy 不执行审批、挂起、工具调用或结果回传；上层可通过真实 Core Operator/Condition/Suspension 组合。ToolDecision、ToolOperation 可在必要时按 Pydantic 序列化，LLMToolCall/Result 使用已有 DTO；PolicyContext、解析后的 kwargs、Policy/Resolver、Tool 实例和 ToolSet 不作为必须持久化的运行时数据，恢复时重新构建或绑定。正常执行不做额外编码，暂不实现 Codec。

Phase 3.3 新增 policy.py，更新 base.py、function.py 与 tools/__init__.py，导出 ToolAction、ToolDecision、ToolOperation、PolicyContext、PolicyResult、ToolPolicy、OperationResolver、evaluate_tool_policy。保持 ToolSet 实现、Models、Providers、Core 与依赖不变；迁移现有自定义 Tool 测试实现及公开导出断言。不得恢复 PreparedToolCall、声明式条件/路径/正则引擎、OperationSchema、PolicyExplanation、额外权限管理器或审批运行时。详见 [PHASE3.3.md](requirements/PHASE3.3.md)。

## 7. 执行环境（Environment）

*状态：独立 Environment 抽象暂缓（AD-009）；具体工具自行绑定必要资源。*

- Workspace、文件系统、命令/进程、环境变量等是工具操作的资源，不要求当前存在统一 Environment、Backend、Service 或环境管理器。FileTools 与 CommandTools 分别构造绑定本地 workspace，后者持有独立进程资源与 Shell/env 配置；不要求统一环境对象。
- Workspace 是路径解析及未来权限判断的基准，不是沙箱；相对路径以其为基准，不改变全局 cwd，支持显式外部路径。产品侧的资源分配、Workspace 管理、远程主机/Docker、安全隔离等另行按真实需求设计。
- 目前不预建 environment 模块、统一后端 Protocol 或跨资源生命周期框架。

## 8. 预定义工具（Built-in Tools）

### 8.1 公共原则

具体工具复用 Tool/FunctionTool/ToolSet，不新增 BuiltinTool 基类、专用集合、执行协议或通用 ToolOutput。Phase 4.1 重新实现以 V2 约千行文件工具为起点，直接复用成熟算法并删除旧层，优先标准库及现有依赖；不自研完整 Glob、Diff、文件复制/删除引擎，不按 LOC 硬性验收，详见 AD-012。允许普通 class、函数或工厂持有所需资源。文件工具首先使用 Python 原生文件 API 和必要第三方库（regex、pathspec），不依赖 Shell/CLI；未来可在不改变工具语义时替换实现。命令与进程管理合并为 CommandTools（Phase 4.2）；Web/HTTP、Python、Task 等其他工具按实际需求后续设计。

### 8.2 FileTools（Phase 4.1）

公开 autoagent.agent.builtins.files 与 builtins 中的 FileTools、FileEdit、FileChange。FileTools(workspace, *, max_output_bytes=50*1024, ignore_directories=..., on_change=None) 是普通 class，构造期绑定存在的规范化目录；公开稳定只读 workspace 属性、七个稳定 FunctionTool 属性和 Iterable[Tool]，可直接 ToolSet(files) 或选择部分工具。不同实例绑定独立 workspace；不继承 ToolSet、不增加 FileService/Backend/ToolGroup。

| Tool | 参数 | 语义 |
| --- | --- | --- |
| read_file | path, offset=1, limit=2000 | 1-based 行号、流式 UTF-8/BOM/UTF-16 BOM 文本；图片返回 TextContent + ImageContent |
| write_file | path, content | UTF-8 创建/完整覆盖，自动创建父目录 |
| edit_file | path, edits | 原文批量非重叠精确替换，FileEdit(old_text,new_text,replace_all=False)，允许 no-op，返回摘要及预算允许时的紧凑有界 diff |
| list_directory | path=".", limit=200 | 直接子项、类型、大小、链接 |
| glob | pattern, path=".", limit=200 | 路径 Glob，支持 **，不跟随递归链接 |
| grep | pattern, path=".", include=None, regex=True, ignore_case=False, context=0, limit=100 | regex 库正则超时或字面匹配，输出匹配行和上下文 |
| manage_files | operation, path, destination=None, overwrite=False, recursive=False | 合并 stat/mkdir/copy/move/delete，支持文件及目录，共性参数，无 discriminated union |

- 关键参数通过 Annotated/Field 描述，FileEdit 禁止未知字段。文本输出默认 50 KiB，Read 默认 2000 行、单行展示 2000 字符，截断明确提示（无 column）；有界按需读取、扫描/遍历预算（可复用 V2 有界读取与标准库 I/O，不强制自研流式状态机），不把完整 Edit/Write 文件大小限制误用于流式 Read 或管理大文件。搜索支持 pathspec 嵌套 Gitignore 及默认可覆盖的忽略目录，不默认忽略所有隐藏项。部分结果如实标注，不能把未完整扫描宣称为无匹配。
- 内容操作跟随显式有效文件链接，原子写入在真实目标目录完成，保留链接；管理操作针对末级链接本身。递归不跟随发现的链接/junction。Edit 保留原编码、BOM、未修改区域及换行；所有 edit 基于同一原文验证，区间不得重叠。巨大扩张预先校验预算，高密度合法替换不得构造过量中间对象。no-op 合法，不写入、不发变更通知。管理工具默认不覆盖、删除非空目录需显式 recursive，目标为完整路径，不做目录事务或回滚。
- 所有磁盘 I/O 经 asyncio.to_thread，不改 FunctionTool 的通用同步执行语义；长循环、锁等待和原子提交前协作检查取消。进程内共享路径锁（可复用 V2 或固定分片）协调同真实目标 Write/Edit；Edit 复核原始字节，提交后不回滚。标准库批量复制/删除等操作可在调用边界检查取消，已开始的操作可能继续完成；不为细粒度取消重写成熟文件操作。无跨进程事务、硬超时或安全隔离保证。
- FileTools 不感知 Provider；多模态工具结果由通用 Adapter 处理，见 §5.9.3、§5.10。普通错误复用 FunctionTool 的 LLMToolResult，不恢复 V2 结果 DTO 或 metadata。
- 具体参数、默认预算、路径/链接、匹配、编码及验收以 [PHASE4.1.md](requirements/PHASE4.1.md) 为准。

### 8.3 文件变更通知与 Diff

FileTools 构造时可选 on_change: Callable[[FileChange], None]，普通同步回调，不新建 EventBus/ToolContext 或改变 ToolResult。FileChange 为本模块业务 DTO：operation（create/modify/delete/move/copy）、绝对 path、可选 destination、is_directory、可选 diff（Unified Diff）、diff_truncated、可选 additions/deletions。目录/二进制/超预算可无文本 Diff。计算与输出均有界，UI Diff 预算与 LLM 输出独立；不绑定回调时无须额外 UI Diff。优先复用 V2 difflib，普通小文本生成标准 diff，复杂或大规模比较可明确省略/截断并返回摘要；无需两套自定义算法。Edit 的模型侧紧凑 diff 与 UI 变更数据分离，Diff 无法生成不影响合法文件操作。

成功提交实际变化后、释放文件锁后，在 I/O 工作线程同步通知；无变化或未提交失败不发虚假通知，目录操作只通知目录级变化。回调可并发，普通异常记日志而不改变已成功的文件操作结果；消费者负责线程安全、记录、聚合、渲染。取消后已发生的副作用不回滚，通知尽可能反映实际变更；不保证全局顺序、持久化、exactly-once 或事务一致性。

上层可直接用线程安全队列收集。未来正式 Agent Orchestration 可通过每调用独立 ContextVar 收集 FileChange、Operator Output 与 UserEvents.call_output 映射 type/data，再通过 Invocation.user_event_handler 交付；现阶段仅为可行组合方向，不提供临时 Workflow/编排示例或跨包测试。FileTools 不依赖 Core，不知道 Session/Invocation/Tool Call；可靠审计由外部消费者负责。详见正式需求 §9。

### 8.4 后续权限

Phase 4.1 与 Phase 4.2 不实现 Rule Policy、内置 OperationResolver、审批或安全隔离，不默认绑定 Policy。负责人确认优先建设实际工具能力，Rules 与各工具的资源事实设计统一暂缓（AD-014）；此前讨论的 FileRule、RulePolicy、递归授权均未定稿，不作为实现要求。保留 workspace/path 与集中路径处理供未来使用；审批窗口 TOCTOU、递归子路径授权及 OS 隔离另行设计。现有 §6.8 函数式 Policy 契约不变，不将工具宣称为安全授权系统。

### 8.5 CommandTools（Phase 4.2）

公开 autoagent.agent.builtins.commands 与 builtins 中的 CommandTools。普通 class 构造绑定已存在的 workspace，持有 Shell、环境覆盖、预算和本实例的进程集合。两个稳定 FunctionTool 属性及 Iterable，可直接 ToolSet(commands) 或选择部分工具；支持 async with 与幂等 aclose。默认 max_output_bytes=50 KiB、max_retained_bytes=1 MiB、max_running_processes=8、max_records=32、default_timeout=120 秒，均为可配置默认值，不设 V2 固定 600 秒上限。

| Tool | 参数 | 语义 |
| --- | --- | --- |
| execute_command | command: str \| list[str], cwd=".", timeout=None, yield_seconds=10, stdin=None, keep_stdin_open=False | str 经绑定 Shell；list 直接 argv；启动并短暂等待，完成即返回结果，否则返回存活进程 ID |
| manage_process | operation, process_id=None, cursor=None, wait_seconds=0, text=None, close_stdin=False | read/wait/write/terminate/list，共性平坦参数；非消费式输出读取 |

- cwd 相对 workspace，可显式使用外部目录；不改变全局 cwd，不维护持久 Shell 状态。默认 Bash（Linux/macOS），Windows 优先 pwsh 后 powershell；显式 Shell 不静默替换。默认完整继承当前进程环境，env 覆盖，不修改 os.environ。普通 Pipe，不引入 PTY、远程后端或安全沙箱。
- 使用 asyncio.create_subprocess_exec，合并 stdout/stderr，持续异步排空单管道；增量 UTF-8 解码后有界保留最近输出。显式 Cursor 为归一化 UTF-8 流的绝对字节偏移；首次执行从 0 读取仍保留数据，后续 cursor=None 为最新预览，传 next_cursor 增量读取。读不消费缓存；过期/非法位置及截断如实反馈。has_more 表示当前已缓存的未返回数据，与进程终态分离。无双流索引、逐行 Preview 或日志引擎；长期日志使用命令重定向和 FileTools。
- yield/read/wait 仅限制本次等待，不中止进程；硬 timeout 自启动计时，独立监控，无轮询也能触发，timeout=None 使用实例默认，0 或默认 None 可无硬期限。返回普通 JSON-compatible dict，经现有 FunctionTool 转文本；state、exit_code、output、process_id、next_cursor 等表达实际状态。非零退出/超时/停止是进程结果，不混同启动错误；普通异常仍由 FunctionTool 转错误，取消正常传播。
- 实例持有 opaque ID、进程及有界记录；启动前预留容量，仅淘汰完成记录；交付前取消清理实际启动的进程，交付后 read/wait 取消不杀后台进程。POSIX 进程组清理，Windows best-effort 系统进程树清理；继承管道、超时、terminate/close 必须有界，不承诺清理主动脱离管理的进程。实例关闭清理自身所有记录，不依赖 Session/Invocation/Host；不支持进程资源 checkpoint、Host 重启重连或隐式命令重试。显式 Cursor 只保证仍保留数据可重读。
- 直接复用 V2 execution 的成熟 subprocess、缓冲、取消/清理及 Shell 解析代码，删除 Service/Backend/ToolGroup/ToolContext 和旧 Session 管理层。优先标准库，不新增依赖；详细契约、验收及固定源码函数级复用清单见 [PHASE4.2.md](requirements/PHASE4.2.md) §9。

## 9. MCP Integration

*状态：Phase 5 已独立验收（2026-12-14），详见 [最终验收](reviews/PHASE5-ACCEPTANCE.md)。*

直接采用官方 MCP Python SDK 2.x Client；本模块不是 MCP 客户端框架或管理平台。连接、协议协商、Stdio/Streamable HTTP/旧 SSE、认证与客户端回调由官方 SDK 实现；Host/Agent App 或调用者负责连接所有权及 context 生命周期、用户认证交互、Token 持久化、配置、启停、重连、工具刷新及权限。AutoAgent 借用已经连接的 Client，不创建/关闭连接、不修改配置或注册回调。

- MCPTool(client, remote_tool, *, name=None) 直接实现现有 Tool Protocol（definition、policies、operation_resolver、parse_arguments、ainvoke），不继承 FunctionTool。远端 name/description/input_schema 映射 LLMToolDefinition；保留 remote_name，支持本地别名。jsonschema 与离线 referencing Registry 验证原 Schema，不重建 Pydantic Model、不访问外部引用、不强制转换或填充默认值。Policy 使用现有 §6.8，不新增默认规则。
- ainvoke 调用官方 Client.call_tool，将 CallToolResult 映射当前 LLMToolResult，保留 call_id、name、is_error 与现有 Text/Image/Audio/VideoContent；嵌入资源按 MIME 转换，resource_link 仅文本引用，不隐式读取。structuredContent 保留 native["mcp"]["structuredContent"]，无普通 content 时提供 JSON 文本；不新增公共结果/来源 DTO。普通错误返回 is_error，取消传播，不额外重试业务调用；官方协议交互仍由 SDK 处理。
- load_mcp_tools(client, *, prefix="") 使用官方 list_tools 分页、重复 Cursor 检查，返回普通 list[MCPTool]。多个连接/本地工具通过现有 ToolSet 组合；名称冲突由 ToolSet 拒绝，刷新由外部再次发现并修改集合。无额外缓存、Registry、自动重连或多服务管理器。
- Resources/Prompts/Completion、Sampling/Elicitation/Roots、Progress/Logging、OAuth、订阅等直接使用官方 API；Context 和 Agent 编排后续按需组合。不恢复 V2 Token Storage、OAuth callback server、Core Operator、astream 或任务恢复框架。
- 可选 mcp extra，锁定官方 2.x SDK 与 JSON Schema 依赖，懒加载；不要求 v1/v2 双轨。复用 V2 tools.py、content.py、client.py 分页/适配的成熟部分。独立本地 Server 测试和三平台 CI 按 AD-013/015；完整契约、源码引用及交付见 [PHASE5.md](requirements/PHASE5.md)、AD-016。

## 10. Skills

*状态：Phase 6 已独立验收（2026-12-14），详见 [最终验收](reviews/PHASE6-ACCEPTANCE.md)。*

Skill 是知识、指令与资源访问对象，不是 Tool、Agent 或 Runtime。采用 Skill Protocol（metadata/name/description/location、read、list_resources、read_text、read_bytes）统一使用接口，当前仅实现 DirectorySkill；未来其他来源直接实现相同 Protocol，不预建 SkillSource/Backend/Factory。同步普通 Python 方法，不耦合 Tool/Provider/Core/Host，任意自定义 Workflow 或 Operator 均可直接读取资源。

- SkillMetadata 是可序列化的标准元数据 Model，保留未知扩展；不实施 allowed-tools、disable-model-invocation 等行为，不强制严格名称/目录长度等非关键规范。DirectorySkill(directory) 持有本地目录及 SKILL.md 路径，location 为通用字符串引用；本地 path/directory 是实现便利属性，未来远程 Skill 不强制拥有本地 Path。
- metadata 构造时解析，read 返回当前 Markdown 正文，list_resources 返回稳定的相对资源路径列表，read_text/read_bytes 直接读取实际资源。路径相对于 Skill，不是 FileTools workspace，不引入独立权限或沙箱；保留内部合法路径访问，不自动执行或读取所有资源。无 Snapshot/Revision/Freeze/分页/资源 DTO/固定资源预算。
- discover_skills(roots, *, on_error=None) 只发现显式本地 roots 的直接子 Skill 目录，返回普通 list[DirectorySkill]；重复目录去重，同名冲突明确失败或回调处理。render_skill_catalog(skills: Iterable[Skill]) 只用 name/description/location 返回 XML 文本，不注入 Context、不设定 Message Role、不读取正文、不自动过滤。
- ReAct/Coding Agent 仅需发现与 Catalog，将本地位置交给现有 FileTools / CommandTools；不提供 Skill 专用 LLM Tool、ScriptRunner 或 Core Operator。自定义 Workflow 可直接使用通用 Skill 资源方法。安装、更新、远程实现、配置、选择、权限与 Prompt/Context 组合由外部负责。
- 可选 skills extra（PyYAML）、懒加载，复用 V2 元数据解析及发现思路，按 AD-013/015 独立测试与三平台 CI。正式契约、源码参考和验收见 [PHASE6.md](requirements/PHASE6.md)、AD-017。

## 11. 长对话历史与上下文工程（Context Engineering）

*状态：Phase 7 与 Phase 8 联合设计，Agent Workflow 优先（AD-018，2026-12-15）；历史模式、工作历史替换与 Invocation 级 Session 绑定已确认（AD-019/020/021），具体接口待定。*

- Agent Workflow 构建时直接接受默认资源，不绑定 Session 或 SessionStore，也不强制 AgentResources 容器。创建 Invocation 时通过通用 Runtime Bindings 绑定 Session 对象；Agent Operator 在执行期间经 RuntimeAPI 读取该对象，不读取 SessionStore 或 Session ID。未绑定 Session 时使用 Local 模式，工作历史由 Invocation Context 管理；绑定 Session 时实时读取及追加外部工作历史，不维护另一份完整历史。一个 Turn 可包含多轮模型、工具及审批交互，两种模式共用编排。Core Runtime Bindings 尚待实现（AD-021）。
- Session 提供历史读写及资源查询能力，外部可通过 session.create_invocation(workflow, ...) 便利地绑定 Session；SessionStore 独立于 Workflow，仅由外部管理或由 Session 自行使用。SDK 不接管宿主 Session 生命周期、持久化或调度。Session 资源按需实时读取，已指定项覆盖 Workflow 默认值，未指定项沿用默认值；外部控制更新时机。具体 Protocol、单次调用资源一致性、写入及 Retry/Recovery/Fork 边界待设计。
- Conversation 是 LLM 使用的实时工作历史，不承担完整用户聊天归档。压缩成功后直接以新历史替换当前工作历史，后续消息继续追加；Local 更新 Invocation Context，Session 更新外部历史。用户展示及历史回顾使用独立 User Events 记录，由外部负责可靠持久化；不假设 Core 的尽力投递 Handler 能保证完整归档。无需为压缩保留另一份完整原始 Conversation、范围映射或版本系统。此语义不要求删除既有 Checkpoint、事件或外部自行保存的数据（AD-020）。
- ContextPolicy 与 Session 历史存储分离，可作为 Workflow 默认配置或 Session 动态覆盖资源；Local 和 Session 均可压缩，结果由编排提交至对应历史所有者（AD-020/021）。具体算法、预算、触发、范围选择、运行统计与接口待设计。
- Token 统计/估算与上下文预算、长历史摘要和压缩、工具输出裁剪与替换、Prompt Cache 友好的上下文组织。
- 文件、MCP Resources、Skill 等信息来源的按需组合；记忆提取、检索、注入等通用能力，不绑定具体存储或数据库。Conversation 属于 SDK 数据，Session 的管理、持久化及用户产品行为属于 Application/Host。
- 先设计实际 Agent Workflow，根据其数据流与执行需求确定最小 Conversation、Context 和 Request 契约，与编排共同迭代；不以全部 Context Engineering 完成为编排前置条件。高级压缩、预算、Cache、Memory 按实际需求推进。具体数据结构、策略及交付子阶段待设计。

## 12. Core 集成与 Agent 编排（Agent Orchestration）

**现行测试边界（AD-013）**：Phase 1–7 基础组件以包内功能/组合测试及独立使用示例为主，不强制构建临时 Core Workflow、StreamReducer、工具路由、权限分支或根目录跨包测试。真正的跨包端到端测试留到正式 Orchestration/Host 功能产生时。上文及历史阶段需求的 Core 集成验证条款仅作历史证据，不再作为现行交付要求；不改变组件本身与 Core 原生数据/执行契约的兼容目标。

*状态：Phase 8 与 Phase 7 联合推进，优先设计 Agent Workflow（AD-018）；具体编排契约待确认。此前 ROADMAP 的 Phase 4 已重新编号；历史验证证据不受影响。*

- 基于 Core 的 Operator、Stream、Map、Condition、Suspension、Workflow 等组合 Provider/LLM 调用、ToolSet 查找、Policy 路由、Tool 执行、Context 与结果聚合；审批/挂起及恢复使用 Core 能力，由上层组织实际授权与执行的关联。
- 后续讨论可复用 Agent Loop、ReAct、Plan、Agent Workflow Builder、多 Workflow/多 Agent 调用与交互，不预设产品级父子 Agent、Host 或 Session 继承机制。
- Core 是通用 Runtime；不在 Agent 内再实现 Runtime、Scheduler、Recovery 或持久化引擎。基于已验收 Phase 1–6 组件先明确实际编排需求，再与必要 Context 能力联合设计，不要求提前实现所有可选扩展。

## 13. Phase 7/8 联合设计讨论稿：Session、Request 构建与 Agent Loop

> **状态：暂时讨论方案（2026-12-18），未定稿、未批准实施。** 本节记录负责人提出的需求、讨论中的候选接口、流程及尚未解决的问题，供下一轮设计使用。除 §11–12 与 AD-019/020/021 已确认的内容外，本节不构成正式设计契约、开发需求或验收标准，不替代既有决策。特别是历史读写时机、缓存、压缩接口和节点划分仍可以重新设计。

### 13.1 使用方式与绑定边界

讨论希望从 Agent App 的实际使用出发：Workflow 是可复用定义，Session 是聊天历史和 Agent 上下文的管理对象，包含外部可控制的运行资源，但不负责 Workflow 的编排或模型请求构建。Workflow 与 SessionStore 分离；同一 Workflow 可供不同 Session 使用，也可以完全不使用 Session。直接把默认资源传给 Builder，不强制使用 AgentResources 或额外 Runner。

以下为期望的使用体验（示意，非现存 API；SessionStore 的创建、存储及同步/异步接口由实际实现决定）：

```python
workflow = build_agent_workflow(
    provider=provider,
    model=model,
    instructions=instructions,
    tools=tools,
    skills=skills,
    context_policy=context_policy,
)

store = InMemorySessionStore()
session = store.create_session()

invocation = session.create_invocation(workflow, input=user_input)

# Equivalent explicit binding.
invocation = Invocation(
    workflow,
    input=user_input,
    bindings={"session": session},
)

# Local mode, still supports context compression.
invocation = Invocation(workflow, input=user_input)
```

前两种 Invocation 创建方式应表达相同的绑定语义，而非不同执行模式。其中 `session.create_invocation` 仅是便利入口，不能成为唯一入口；同样可接受 WorkflowIR。Operator 通过拟议中的 Core 通用 RuntimeAPI 读取实际 Session 对象：

```python
session = RuntimeAPI.current().bindings.get("session")
```

不暴露 SessionStore、session_id，亦不把绑定身份放进可被 Workflow 修改的 `Invocation.context`。Runtime Bindings 与业务 Context 区分；具体只读映射、外部对象引用生命周期、恢复时重新绑定等属于尚待确认的 Core 通用契约。Agent 不另造绑定、恢复或调度机制。

资源（provider、model、instructions、tools、skills、context_policy 等）可以有构建时默认值，也允许 Session 提供运行期覆盖，外部决定更新的时间。未指定的资源使用 Builder 默认值，明确设置的 None 与未设置需要区分。每个消费边界读取其需要的当前资源；同一次 LLM 调用的 Provider、模型、请求配置需要保持相容，Tool 执行时仍需遵守 AD-006/007 的动态查找及审批关联语义。不因使用 Session 将这些资源永久固定在 Workflow 或 Invocation 的初始快照上。单次调用到底如何固定必要资源及何处重新解析，仍待设计。

### 13.2 Session 与数据模型的候选接口

Session 对 Workflow 提供历史读写及资源访问，不要求 Session 负责 prepare_request，不拆成多个强制实现的 HistoryStore、ResourceStore 等协议，不新设用途不明的 HistoryContext。SessionStore 与生命周期/数据库管理依旧由外部负责。

候选最小 Protocol 示例（方法名、参数、数据返回方式均未确认，用户可以自行实现）：

```python
class Session(Protocol):
    async def get_resource(self, name: str, default: Any = None) -> Any: ...

    async def get_history(self) -> list[LLMItem]: ...

    async def append(self, *values: LLMItem | LLMResponse) -> None: ...

    async def replace_history(self, history: list[LLMItem]) -> None: ...
```

`create_invocation` 可以作为实现上的便利方法；是否写入最小 Protocol 尚待决定。上例中的 `get_resource` 为返回默认值的候选形式，并不规定覆盖值的内部存储或查找策略。

现有 Models（§4）之间的关系：

- `LLMItem = LLMMessage | LLMReasoning | LLMToolCall | LLMToolResult`。它是统一的交互项，而非完整模型调用结果。
- `LLMRequest.input` 与 `LLMResponse.output` 均为 `list[LLMItem]`；`LLMResponse` 额外持有 model、finish_reason、usage、native 等响应级数据。当前 usage 属于 `LLMResponse`，不属于单个 Item；不因为 Session 设计随意改变已验收 Models。
- 用户输入转换为相应交互项（通常是 user Message），LLM 返回 Response，其 output 可进入工作历史；Tool 执行结果转换为带对应 call_id 的 LLMToolResult，再进入工作历史。历史中的 Item 可作为下一轮 Request.input 的素材。流式过程以 `LLMStreamCompleted.response` 为最终结果，不把增量 chunk 与最终输出重复追加。
- 讨论倾向使用同一个 `append` 写入用户输入、完整 LLMResponse、Tool Result 或一批结果，不为 LLM 专设 record_response，也不为 Tool 专设 record_tool_response。接受 Response 可以让实现同时获取 output 和 usage 等元数据；读取 LLMItem 历史时应返回工作交互项，而不是把整个 Response 当作一个 Item。响应级信息的存储、查询、压缩后保留和统计范围，以及是否需要修改 append 的参数形式，尚未确定。

### 13.3 Prepare Request 与 ContextPolicy 的候选流程

负责人指出：Prepare Request 应负责完整的 LLM 输入构建，包括 Prompt、Skills 列表、Tools 列表、历史、最新消息、时间、Todos 等实际需要的信息。不能先随意构造一个混合请求，然后默认把 `request.input` 等同于可持久化历史，直接压缩并替换 Session 历史；这会混淆不同信息的所有权，并可能把临时注入内容写入长期历史。

候选思路：把一次完整的准备操作组织为以下过程，而不是在 Session 中实施 prepare_request：

1. 解析本轮需要的资源，取得当前工作历史及最新输入；最新用户消息若已进入工作历史则不再重复加入。收集本轮实际需要的其他上下文来源，例如 Instructions、Skills/Tools 声明、当前时间、Todos、检索/记忆结果及模型选项。
2. 明确哪些内容属于可继续用于后续轮次的 Conversation，哪些内容仅用于本轮请求。动态注入的系统信息、工具声明等不因为参与构建请求就自动进入历史；具体内容生命周期由其来源与构建策略决定。
3. 根据 ContextPolicy 和完整候选请求的 Token 预算，判断是否需要处理可压缩部分。预算需要考虑 Instructions、工具声明、其他输入与输出预留，而不是只计算历史。候选构建可使用同一轮收集的信息反复估算，避免重复读取外部数据或引入副作用。
4. 历史若发生实际变化，由编排在适当时机更新历史所有者（Local Context 或 Session）；无变化不要求替换。仅替换真正属于 Conversation 的内容，不用整个临时 LLMRequest.input 覆盖它。写入边界、失败行为及是否先提交后调用模型仍待讨论。
5. 构建并返回要发送给模型的完整 `LLMRequest`，保证与实际执行的模型/Provider 配置一致。

ContextPolicy 与 Session 相互独立。它可随 Workflow 提供默认配置，也可由 Session 动态覆盖；无 Session 时仍可使用相同的压缩能力。配置可表达模型上下文窗口（例如 1M tokens）、压缩/裁剪策略及预算等，何时更新由外部控制。具体配置结构未定。

一个候选接口是让 ContextPolicy 获得工作历史和构建完整候选请求的能力，而不是让它直接查询 Session 或持久化结果：

```python
class ContextPolicy(Protocol):
    async def process(
        self,
        *,
        history: list[LLMItem],
        build_request: Callable[[list[LLMItem]], LLMRequest],
    ) -> list[LLMItem] | None: ...
```

其中 `None` 暂表示历史无需替换，返回新列表暂表示候选工作历史。回调闭合本轮已收集的其他信息、接受候选历史并构造完整请求，供策略估算/处理后的请求构建使用，不应隐式写 Session。本原型只覆盖历史压缩场景，不表示已确定 ContextPolicy 的完整能力；如果同时需要处理临时输入、工具输出、响应 usage 或多种预算，应重新审视该接口。ContextPolicy 可调用摘要模型，但不接管 History 所有权或 Workflow 生命周期。

讨论中的可替换性：允许使用者替换请求构建逻辑（例如 Builder 接收可选 request_builder）、上下文策略、历史实现和资源来源，亦可直接组合底层 Operator 构建自行定义的 Workflow。是否抽象独立 RequestBuilder Protocol、其签名及如何插入额外上下文来源仍未定，不要求为了抽象而新建容器或层级。

### 13.4 Agent Workflow 候选数据流

目标是使流程以当次执行的数据为中心：LLM Response 决定是否存在 Tool Call，Tool 执行/审批/聚合产生下一轮结果；不通过回查 Session 历史判断 Agent 是否结束，也不让每一个 Operator 都依赖 Session 才能执行。

以下仅为候选节点关系（不是确认的静态图或强制节点划分）：

```text
Start / accept input
    -> Append user input (once)
    -> Prepare Request
    -> LLM Call (stream / non-stream)
    -> Append response
    -> Route from current LLMResponse
         | no more tool calls -> Finish
         | tool calls         -> Tool policy routing
                                  | allow -> Execute
                                  | ask   -> Suspend / approve -> Execute or reject
                                  | deny  -> Error / rejected tool result
                                -> Aggregate tool results
                                -> Append tool results
                                -> Prepare Request (next model round)
```

- LLM Call 使用 Prepare Request 输出的完整请求；流式输出供 User Events 和最终 Response 使用，工具路由根据本轮权威 Response 的 tool_calls 等实际结果进行。
- Tool 沿用 ToolSet、Policy 与 Core Map、Suspension 等能力；工具执行、拒绝、错误或审批结果正确关联对应 call_id。并行工具执行后的结果可以聚合后批量追加，不要求每个 Tool Operator 都读写 Session。
- 上例把 Append 作为可复用的写入步骤分别用于用户输入、Response 和 Tool Result；不是要求不同类型各有一个 Session API。讨论独立写入节点是为了使写历史失败时有机会独立重试而不重做模型调用或工具副作用，不能据此承诺天然 exactly-once；也可以选择在其他边界批量提交。
- 批量追加需权衡挂起期间的可见性与持久性：若部分并行工具已完成、其他工具仍等待审批，统一聚合后提交会延迟已完成结果的持久化。未来可比较逐项写入、按分支/轮次写入或缓冲方式。
- Workflow 的执行进度、轮次、当前 Response/Tool Call/聚合结果、结束条件等，应由当前节点数据流及必要的 Invocation Context 承载，不由 Session 聊天记录反推。Invocation 级统计、Todos 等是否进入 Session 取决于其需要的生命周期，不能一概存入聊天历史。
- 绑定 Session 时使用对应外部历史，Local 时使用 Invocation Context，本节讨论的两者共用同一编排思路；不为 Local 另写一套 Agent Loop。UI 所见 User Events 与模型工作历史仍按 AD-020 分离。

### 13.5 Session I/O 压力与历史同步（方案比较，未决定）

负责人提出：如果 Session 由数据库直接实现且没有内存缓存，所有节点每次立刻读写 Session、甚至查询历史决定流程，会导致不必要的 I/O 和存储压力。即使每轮只全量查询一次历史，历史不断增长且未压缩时，累计读取数据量仍可能随轮次近似二次增长。

| 候选方案 | 运行时历史读取/写入 | 优点与问题 |
| --- | --- | --- |
| A. 直接使用 Session | Prepare 阶段每轮读取所需历史；用户输入、模型响应、工具结果等在选定边界写入，避免路由回查 | 符合当前外部历史所有权；若 Session 不缓存，全量读取和细粒度写入较昂贵 |
| B. Invocation 内工作历史 | 开始时加载一份历史，执行过程消费/更新本地工作副本，在合适边界增量或批量同步外部 Session | 减少重复读取；必须解决副本一致性、外部更新、写入失败、Checkpoint 体积、恢复/并发与历史所有权。可能改变 AD-019/021 当前语义，需负责人另行批准 |
| C. Session 实现内部缓存 | Session 对外保持相同契约，实现内部缓存工作历史、增量更新存储或选择受控刷新 | Workflow 无须感知缓存/数据库；可先作为实现层优化方向，但缓存失效、跨进程一致性、持久化保障、生命周期由实际实现处理 |

讨论中的初步倾向是让 Session 的存储实现自行决定是否缓存，同时让 Workflow 减少无意义 I/O、避免为分支判断再查历史。并未确定必须选 C，也不要求所有 Session 实现都带缓存。不应为了减少 I/O 就隐式禁止不缓存的 Session 实现或永久保留第二份完整历史。若业务需求更适合 B，需要显式重新讨论现有历史所有权。

写入粒度的示意：以 20 个各有 5 个工具结果的模型轮次、1 条初始用户消息为例（忽略其他消息、压缩、最终无工具模型轮次及异常；假设一次 append 对应一次写操作），逐项追加为 121 次，Response 与整批工具结果分别追加为 41 次，每轮整批提交为 21 次，整个 Invocation 结束后一次提交为 1 次。这只是调用/写入次数的理论比较，不是数据库 benchmark；实际事务、缓存、事件可见性、挂起与恢复要求会影响选择。结束后才提交还可能在运行中断时丢失未提交历史。

### 13.6 下一轮需要继续确认的问题

1. Session Protocol 的最小职责与实际接口，append 如何接收/归档 LLMResponse、Tool Result 和批次；如何访问响应级 usage 及必要元数据，不破坏已确认 Models。
2. 完整 Request 的构建顺序、扩展点与信息生命周期，ContextPolicy 是否采用上述候选形式，何时压缩、如何预算、压缩工具调用/结果关联及 Provider native 回放。
3. 历史读写的所有权、读取粒度、持久化时机、缓存是否需要在 Agent 或 Session 实现中处理；实时可见性与 I/O 的取舍，包括无缓存数据库实现。
4. 实际核对 Core 能力后确定节点划分、InputMapping/OutputBinding 与 async Operator 的责任；避免在同步绑定函数里做异步存储操作。
5. LLM prepare 与 call 之间、审批与 Tool execute 之间发生资源更改时的调用一致性；资源是否批量读取及一致性范围。
6. 外部写入的幂等、重复执行、失败与挂起期间的持久化，以及 Retry/Recovery/Fork 和 Runtime Bindings 重新绑定如何协作。不得假设 Core Checkpoint 与外部存储提交原子，也不得仅靠独立 Append 节点宣称 exactly-once。
7. 结合实际场景确认 Local 与 Session 模式的统一数据流及可替换组件边界，再确定 Phase 7/8 的正式需求、实现顺序与测试范围。

**本节结束仍处于设计讨论状态。** 在负责人确认具体方案前，不将以上原型当作公共 API，不据此启动 Coding Agent 实现，不新增正式 Decision 或推进 Roadmap 验收状态。
