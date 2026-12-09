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
3. **工具与权限策略（`tools`）**：工具定义、参数校验、执行边界、声明式权限策略与运行时上下文注入。
4. **Core 集成与 Agent 编排**：基于 `autoagent-core` 的能力组合与编排（具体范围待定义）。
5. **长对话历史与上下文工程**：长对话表示、视图管理、估算与压缩（具体范围待定义）。

> 说明：如本地文件系统工具、命令/进程执行、Workspace 管理、MCP、Skills、Plan、子 Agent 协作等扩展能力，现阶段暂不纳入当前设计范围，待上述核心能力稳定后再评估是否引入。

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
  - 基础契约（`models`）保持自包含，不依赖 `providers`、`tools` 或上层编排。
  - `providers` 与 `tools` 聚焦各自职责，避免不必要的交叉引用。
  - 上层编排与上下文工程组合下层能力，不将宿主假设向下渗透。
- **务实约束而非机械禁令**：不设置硬性的 L1/L2/L3 机械导入禁令；依靠清晰的模块划分与代码审查维护结构整洁，确有合理特殊依赖时保持局部可控并显式说明。
- **克制的顶层导出**：`src/autoagent/agent/__init__.py` 保持简洁，不做全量 `import *`。

## 4. 模型与多模态契约（`models`）

`autoagent.agent.models` 定义一套**精简、厂商中立、可扩展**的底层数据契约。核心原则：

- **少而精，不做过度防御**：数据层只用标准 Pydantic v2 表达结构与基本类型，不引入重型防御性校验、跨厂商参数黑名单、URL/MIME/Base64 深度解析器或额外校验依赖（除 `pydantic` 外不引入 `jsonschema` 等库）。协议专属的合法性检查与参数过滤留给 Phase 2 各自的 Provider 适配器处理。
- **厂商中立与可扩展**：不写死单一厂商的协议枚举；通过开放字符串 `protocol`、`LLMNativeData`、`LLMProviderItem`、`LLMProviderOptions` 与 `provider_metadata` 保留扩展点，后续接入新 Provider 只需新增适配器，无需修改本层原型。
- **纯数据契约**：不执行网络请求、SDK 调用、媒体下载/上传或工具执行。

### 4.1 基础模型（`_base.py`）

- **`Model(BaseModel)`**：仅设置 `ConfigDict(frozen=True, extra="forbid")`。
- 浅不可变约定：`frozen=True` 防止字段被重新赋值；嵌套 `dict`（如 `metadata`、`parameters`、`values`、`routing`）按约定视为只读，不做深拷贝或递归冻结。
- 直接使用标准 Python / Pydantic 类型与 JSON 序列化能力（`model_dump(mode="json")` / `model_validate` / `model_validate_json`），不引入自定义 `FiniteFloat`、`Strict*` 包装或 `pydantic_core` 底层调用。

### 4.2 多模态来源与内容（`content.py`）

- **`LLMNativeData(provider_id, protocol, payload)`**：保留特定协议无损回放所需的原生载荷（`protocol: str` 为开放标识，如 `"openai.responses"`、`"anthropic.messages"`、`"google.genai"`；`payload: Any`）。
- **来源抽象（`LLMSource`，按 `type` 判别）**：
  - `URLSource(type="url", url: str, mime_type: str | None = None)`
  - `DataSource(type="data", data: str, mime_type: str)`（Base64 字符串，构造时不解码）
  - `AssetSource(type="asset", uri: str, mime_type: str | None = None)`
  - `ProviderSource(type="provider", provider_id: str, file_id: str, mime_type: str | None = None)`
- **内容块（`LLMContent`，按 `type` 判别，由消息、工具结果与多模态 Embedding 共享）**：
  - `TextContent(type="text", text: str, annotations: tuple[dict[str, Any], ...] = (), native: LLMNativeData | None = None)`
  - `ImageContent(type="image", source: LLMSource, detail: str | None = None, native: LLMNativeData | None = None)`
  - `AudioContent(type="audio", source: LLMSource, transcript: str | None = None, native: LLMNativeData | None = None)`
  - `VideoContent(type="video", source: LLMSource, start_seconds: float | None = None, end_seconds: float | None = None, native: LLMNativeData | None = None)`
  - `FileContent(type="file", source: LLMSource, filename: str | None = None, detail: str | None = None, native: LLMNativeData | None = None)`
  - `LLMMediaContent = ImageContent | AudioContent | VideoContent | FileContent`

> 说明：不引入独立的 `RefusalContent` 内容块；模型安全拒答直接由 `LLMResponse.refusal: str | None` 表达。

### 4.3 平铺有序交互项（`items.py`）

单次请求的输入与单次响应的输出均为平铺有序项序列，以保留文本、思考、工具调用与厂商扩展项的精确顺序：

- `LLMMessage(type="message", role, content, id=None, native=None)`：`role` 为 `"system" | "developer" | "user" | "assistant"`，`content` 为非空 `tuple[LLMContent, ...]`。
- `LLMToolCall(type="tool_call", call_id, name, arguments, id=None, native=None)`：`arguments: str` 保持原始未解析 JSON 字符串。
- `LLMToolResult(type="tool_result", call_id, name=None, content=(), structured_content=None, is_error=False, metadata={}, id=None, native=None)`：支持可选 `name`（兼容 Gemini 等要求携带函数名的协议）、多模态 `content` 与直接的 `structured_content: Any = None`。
- `LLMReasoning(type="reasoning", text=None, summary=(), signature=None, encrypted_content=None, redacted=False, id=None, native=None)`：兼容明文思考、摘要、签名（Anthropic / Gemini）、密文回放（OpenAI）及脱敏/隐藏思考块。
- `LLMProviderItem(type="provider_item", provider_type, native, id=None)`：厂商专属扩展项（如 hosted tool 活动），不伪装为本地 `LLMToolCall`。
- `LLMItem`（以上 5 类的 `type` 判别联合）与 `LLMOutputItem`（除 `LLMToolResult` 外的 4 类判别联合）。

### 4.4 请求、响应与结构化输出（`llm.py`）

- **工具声明与选择**：
  - `LLMToolDefinition(name: str, parameters: dict[str, Any], description: str | None = None, strict: bool | None = None)`
  - `LLMToolChoice = Literal["auto", "none", "required"] | LLMNamedToolChoice`（`LLMNamedToolChoice(type="tool", name: str)`）
- **推理与输出选项**：
  - `LLMReasoningOptions(enabled: bool | None = None, effort: str | None = None, budget_tokens: int | None = None)`
  - `LLMTextOutputFormat`：`LLMTextFormat(type="text")` | `LLMJsonFormat(type="json_object")` | `LLMJsonSchemaFormat(type="json_schema", name: str, json_schema: dict[str, Any], description: str | None = None, strict: bool = True)`（提供 `from_type(annotation, name=...)` 便捷方法，基于 `pydantic.TypeAdapter` 生成 JSON Schema）。
  - `LLMOutputOptions(modalities=("text",), text_format=LLMTextFormat(), audio=None, image=None)`：`modalities` 支持 `"text" | "image" | "audio"`；`audio` 与 `image` 为可选 `dict[str, Any]`，保持轻量可扩展。
  - `LLMProviderOptions(protocol: str, provider_id: str | None = None, values: dict[str, Any] = {})`：透传协议专属选项，不做跨厂商键名黑名单过滤。
- **`LLMRequest`**：`model`、`instructions`（`str | tuple[TextContent, ...] | None = None`）、`input`（非空 `tuple[LLMItem, ...]`）、`streaming`、`routing`（纯应用层路由提示，不发往模型 API）、`reasoning`、`tools`、`tool_choice`、`parallel_tool_calls`、`max_output_tokens`、`temperature`、`top_p`、`stop_sequences`、`output_options`、`provider_options`。仅做最基本检查（`input` 非空、工具名不重复）。
- **`LLMUsage`**：`input_tokens`、`output_tokens`、`total_tokens`、`reasoning_tokens`、`cache_read_tokens`、`cache_write_tokens`、`native`。
- **`LLMResponse`**：`model`、`output`、`finish_reason`（`"stop" | "tool_calls" | "length" | "content_filter" | "other"`）、`refusal: str | None = None`、`usage`、`provider_response_id`、`provider_metadata`。
  - 便捷属性：`.text`、`.tool_calls`、`.reasoning`、`.media`。
  - 轻量结构化解析：`LLMStructuredOutputError` 与 `LLMResponse.parse(target_type: type[T]) -> T`，在无 `refusal` 且 `.text` 非空时直接调用 `pydantic.TypeAdapter(target_type).validate_json(self.text)`。

### 4.5 流式观测契约（`streaming.py`）

采用按 `type` 判别的联合类型（Discriminated Union）：

- `LLMStreamDelta(type="delta", item_key: str, kind, delta: str, content_index: int | None = None)`：`kind` 支持 `"text" | "reasoning" | "reasoning_summary" | "tool_arguments" | "audio" | "audio_transcript"`。
- `LLMStreamItem(type="item", item_key: str, item: LLMOutputItem)`：单个完整输出项就绪事件（若为 `LLMMessage` 应为 `assistant` 角色）。
- `LLMStreamCompleted(type="completed", response: LLMResponse)`：终态权威响应。
- `LLMStreamChunk`：以上 3 类的 `type` 判别联合。增量与单项事件仅用于过程观测，`LLMStreamCompleted.response` 为唯一权威结果。

### 4.6 Embedding 与工具输出（`embedding.py`、`tool.py`）

- **`embedding.py`**：
  - `EmbeddingItem(content: tuple[LLMContent, ...])`（多模态单条输入）
  - `EmbeddingRequest(model, input, dimensions=None, encoding_format=None, task_type=None, user=None, provider_options=())`：`input` 支持单条或批量 `str` / `EmbeddingItem`，直接复用 `LLMProviderOptions`。
  - `EmbeddingVector(index: int, values: tuple[float, ...] | str)`、`EmbeddingUsage`、`EmbeddingResponse(model, vectors, usage=None, provider_metadata={})`。
- **`tool.py`**：
  - `ToolOutput(content=(), structured_content=None, is_error=False, metadata={})`：承载尚未绑定 `call_id` 的工具执行结果。

## 5. Provider 适配层（`providers`）

Provider 是独立于 Core Runtime 和宿主应用的模型调用基础设施，使用 Phase 1 的统一数据模型。Phase 2 采用原生 `httpx`，不依赖厂商 SDK 或 LiteLLM。实施范围及验收见 [PHASE2.md](requirements/PHASE2.md)。

### 5.1 职责与组合关系

- **Provider Interface**：分别提供 `LLMProvider`（`ainvoke`、`astream`、`aclose`）和 `EmbeddingProvider`（`ainvoke`、`aclose`）。Provider 实例表示配置完成的模型访问连接及协议语义，可调用该连接支持的多个 Model；不承担模型选择或路由策略。允许用户独立实现接口，不强制继承 HTTP 实现。
- **HTTP Provider**：组合 Protocol Adapter 与 `httpx.AsyncClient`，管理连接配置、认证、HTTP 执行、超时、资源释放及调用错误。复用必要公共逻辑，但不新增通用 Transport 抽象或复杂继承体系。
- **Protocol Adapter**：负责统一 Request 到协议 HTTP 请求描述的转换（path、method、headers、query、JSON body），以及响应、流式事件、协议错误与 Native Data 的映射。Adapter 不拥有 Client、凭证或网络 IO，不持有单次调用的可变状态。协议专属的非秘密 header 由 Adapter 表达，连接地址与认证归 HTTP Provider/外部 Client 管理。
- **SSE Parser**：独立处理 SSE 格式，至少向 Adapter 提供 event 与 data；不解释厂商事件。流式状态仅属于一次调用，具体使用独立 Decoder、生成器或等价方案由实现决定。
- **调用者**：负责模型选择、资产准备、重试/Fallback、业务结果判断、历史投影及观测/记账。Provider 不承担这些职责。

### 5.2 调用与请求扩展语义

- `ainvoke(request)` 始终进行非流式调用并返回统一 Response；LLM 的 `astream(request)` 始终进行流式调用并产生 `LLMStreamChunk`。方法决定模式；`LLMRequest.streaming` 仅是上层编排提示，不因其与方法不一致而报错或隐式切换。
- `routing` 不发送至模型 API。Provider 不修改调用者的 Request 或其嵌套数据。
- `provider_options` 是显式的协议原生 JSON body 覆盖机制。只消费 protocol 匹配、且 provider_id 为 None 或匹配当前连接的选项。先编码公共字段，再合并通用协议 Options，再合并连接专属 Options；同一优先级按声明顺序合并，后者优先。采用浅层字典合并，嵌套值整体替换，不递归合并。
- 原生 Options 可以覆盖 model、input/messages、tools 等 JSON body 字段，也可以传入统一模型尚未表达的字段。实际发出的请求允许不同于统一 Request 中的字段，这是有意提供的原生协议逃生口，不是自动模型选择。由调用者承担显式覆盖的语义。
- 最后由实际调用方法决定协议的流式开关，覆盖 Options 中冲突的 stream 值（对不使用 stream 字段的协议由相应请求方式决定）。Options 只进入 JSON body，不控制 HTTP URL、method、headers、query、认证、timeout 或 Client 配置。不以参数名黑名单限制 JSON body 扩展。
- 不维护模型名能力白名单或全局参数过滤；可表达的请求由服务端判断支持性，当前 Adapter 确实无法表达的统一请求应明确报错，而非静默删除或篡改。

### 5.3 响应与流式终态

- 保留有序输出、原始工具参数字符串、推理、Usage、finish_reason 和可映射的 Native Data。拒答、截断及工具调用是模型结果，不自动转为 ProviderError；Provider 不执行 `LLMResponse.parse()` 或上层业务 Schema 校验。
- 流式调用成功时仅产生一个 `LLMStreamCompleted`，之后不产生其他 Chunk。其 Response 是唯一权威结果。Delta/Item 为过程观测，不要求所有协议中间事件粒度一致。
- 增量协议由 Adapter 累积必要内容；提供完整服务端终态的协议优先解码终态。保留可能晚于文本结束到达的 Usage。缺失必要终态、网络中断或远端失败时不得伪造成功 Completed。
- 流式拒答片段由 Adapter 在单次调用内累积，最终写入 `LLMStreamCompleted.response.refusal`，不新增 RefusalContent 或 refusal Delta kind；本阶段不保证拒答文本实时观测。

### 5.4 资源、错误与协议边界

- Client 复用连接池，支持自建与外部注入，提供异步关闭及上下文管理。Provider 仅关闭自有 Client；单次 HTTP Response/Stream 在正常完成、失败、取消或显式关闭时释放，与 Client 所有权无关。
- HTTPX timeout 用于网络读写等阶段，不等同于上层任务总时限。取消正常传播。默认不自动重试、重连、Fallback 或切换模型。
- 提供轻量统一错误契约，区分网络/超时、HTTP/远端、协议失败及不支持的请求；保留适用的原始异常链、provider_id、protocol、HTTP status、request_id、retryable 提示。不得将所有程序异常伪装为网络失败或泄漏凭证。
- Provider 只消费已准备的媒体来源。未解析 AssetSource 由当前 Adapter 明确报告不支持，调用者负责预先解析为可接受的 URLSource、DataSource 或 ProviderSource；Phase 2 不提供 Asset Resolver 注入钩子，不自行访问本地文件或资源存储。
- Native Data 与 ProviderSource 应结合原连接和协议身份处理；支持的同协议回放不得静默丢失信息，不兼容数据明确报告，跨 Provider 历史投影留待后续。原生载荷采用 JSON-compatible 数据，不保存 HTTPX Client 等运行时对象。
- 首批实现 OpenAI-compatible Chat Completions、OpenAI Responses、OpenAI-compatible Embeddings。其他厂商或协议的实际能力差异后续以 Adapter 扩展处理；兼容协议不代表所有厂商扩展均已支持。

Phase 1 Models 保持现有契约；通过真实协议 fixture 验证表达能力。如果确实存在缺失，提供具体用例和最小修改提议，待负责人确认后再调整，不因实现便利预先修改。

## 6. 工具与权限策略（`tools`）

*状态：待设计（Phase 3）。*

待细化内容：
- 工具定义模型（`ToolDefinition`）与声明式注册（`@tool`）
- 参数解析、JSON Schema 校验与错误归一化
- `ToolSet` 集合边界、子集选择与执行钩子
- 声明式权限策略（`ToolPolicy`：`allow` / `ask` / `deny`）与审批模式
- 运行时上下文（`ToolContext`）与外部权限事实注入方式

## 7. Core 集成与 Agent 编排

*状态：待定义（Phase 4，等待 `autoagent-core` 演进后确定）。*

- 本节暂不定义具体接口与图结构，待 `autoagent-core` 稳定且 Phase 1–3 完成后再结合 Core 公开契约设计。

## 8. 长对话历史与上下文工程

*状态：待定义（Phase 5）。*

- 本节暂不定义具体数据结构与压缩策略，待前序阶段完成后再设计。
