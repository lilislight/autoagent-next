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
3. **工具与权限策略（`tools`）**：工具定义、参数校验、执行、纯工具集合与独立权限策略。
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
- `LLMToolResult(type="tool_result", call_id, name=None, content, is_error=False, id=None, native=None)`：支持可选 `name`（兼容要求函数名的协议）、多模态 `content: tuple[LLMContent, ...]` 与错误状态。Phase 3 经负责人确认移除 structured_content、metadata；普通结构化返回值转换为 JSON 文本内容，is_error 保留用于协议语义。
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

### 4.6 Embedding（`embedding.py`）

- **`embedding.py`**：
  - `EmbeddingItem(content: tuple[LLMContent, ...])`（多模态单条输入）
  - `EmbeddingRequest(model, input, dimensions=None, encoding_format=None, task_type=None, user=None, provider_options=())`：`input` 支持单条或批量 `str` / `EmbeddingItem`，直接复用 `LLMProviderOptions`。
  - `EmbeddingVector(index: int, values: tuple[float, ...] | str)`、`EmbeddingUsage`、`EmbeddingResponse(model, vectors, usage=None, provider_metadata={})`。
- Phase 3 移除独立 ToolOutput 模型及其导出；工具函数直接返回普通 Python 数据或已有 LLMContent。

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

Phase 1/2 的历史验收保留。Phase 3 已批准的唯一相关契约调整见 §4.3、§4.6 和 §6：Chat/Responses ToolResult 编码只消费 content，移除 structured_content fallback；其他协议行为不变。is_error 对无专用字段的协议不新增虚构 wire 字段，错误正文仍可见。其他变化仍需负责人确认。

## 6. 工具与权限策略（`tools`）

*状态：2026-12-09 负责人确认设计，待实现。实施与验收见 [PHASE3.md](requirements/PHASE3.md)。*

### 6.1 职责与组成

Tool 是可被 LLM 调用的能力，不等同于 Python 函数。统一 Tool 契约提供 `definition: LLMToolDefinition` 和异步 `ainvoke` 执行入口，并允许实例绑定一个可替换的 Policy、可选 Operation Resolver/Schema。FunctionTool 是本地函数实现；未来 MCPTool 等独立实现同一契约，不强制继承 FunctionTool 或使用 Pydantic 函数签名推导。ToolSet 只管理集合，Policy 只求值；独立权限评估入口组合 Tool、调用和外部事实。无 Tool.check_permission 方法、无 ToolSet 执行代理。

### 6.2 函数工具

- 普通函数/绑定方法被作为工具使用时隐式转换；可选 `@tool` 用于名称、描述、strict、默认 Policy、可选 Operation 元数据，保留原函数普通调用行为。无需公开 from_callable 工厂或手写 schema+handler 定义方式；允许构建 FunctionTool 实例以指定实例配置。
- 从签名、注解、默认值和 docstring 推导 LLMToolDefinition 与 Pydantic 参数模型；同一模型生成 Schema 并校验 JSON 参数。遵循 Pydantic 常规转换，缺失注解可用 Any；支持 Annotated、嵌套模型、默认值。未知具名参数报错；支持实际可表达的签名，不因便利增加 V2 的递归类型限制。strict 是 Provider 声明选项，不是本地全局严格校验。
- 同步 handler 在当前线程直接执行，异步结果正常 await；不默认转线程、不管理调度、超时、重试或并发。资源通过构造函数、类成员、绑定方法、闭包持有；无 ToolContext/ContextVar/依赖注入体系。
- 普通返回值直接转换成 LLMContent：字符串为 TextContent，JSON 兼容数据（含 Pydantic Model、列表、数值、布尔、None）序列化为 JSON 文本；已有 LLMContent 或其序列直接保留。区分普通列表与内容块序列。不强制返回注解或返回类型校验，不提供自定义 Mapper，不引入 ToolOutput 中间模型。
- 参数解析错误在 handler 前返回可供模型修正的统一错误结果；handler 异常和无法转换的返回值转换为统一执行错误结果。框架设置 is_error、原 call_id 和可读 TextContent；不要求工具开发者构造错误对象，不引入业务异常类型树。不得吞掉取消/进程控制信号或将权限引擎/框架缺陷伪装为 handler 异常。错误文本不默认包含堆栈、原始敏感输入或凭证。
- 工具调用结果复用 §4.3 的 LLMToolResult。实际 Provider 支持的媒体类型由其 Adapter 决定；不静默丢弃不可表达的内容。

### 6.3 ToolSet

纯可变字典集合，以 definition.name 为集合内唯一且在注册期间稳定的标识，不增加独立 ID。普通函数隐式转换，Tool 实例直接注册。支持构造、增加、删除、显式同名替换、名称查找、遍历及 definitions；重复注册报错，不同集合可同名。无执行、权限、审批、版本、生命周期、并发、复杂分组或嵌套作用域职责。

### 6.4 权限规则

- Tool 实例至多绑定一个 Policy，多个 Tool 可共享；无 Policy 默认 allow。装饰器默认绑定可以在构建实例时覆盖；运行时可替换、解除绑定（例如 tool.policy = new_policy/None），无需重新创建 Tool 或 ToolSet。声明式规则配置按不可变对象使用，更新用新引用；单独替换不修改其他共享者。应用可批量重新绑定。已开始的执行不因策略更新自动中断，后续权限判断读新引用。
- ToolDecision 仅 action: allow/ask/deny 与可选 reason。ToolPolicyRule 持有 Condition、decision、可选 id/reason；ToolPolicy 持有 default 和 rules，支持 evaluate/explain 与 callable 形式。支持直接绑定普通同步/异步决策函数（facts -> ToolDecision 或 awaitable），不新增函数式策略类。
- Condition 沿用 V2 的字段路径、比较、集合、存在、字符串/数组、glob/regex、数值、all/any/not 与数组元素条件。匹配全部规则，deny > ask > allow；default 只在无规则匹配时使用；combine_decisions 可独立使用。explain 使用同一求值逻辑。支持 Python、dict、JSON 配置；YAML 可按实际依赖需要采用安全解析或由调用者转换，不作为强制新增依赖。
- Policy 消费普通 JSON 兼容 Facts，建议根字段 tool（Definition）、args（有效参数）、context（外部可信事实）、operation（可选）；不固定 Context 结构，不限制通用条件只能访问这几个根字段。不得从 LLM 参数伪造可信事实。Policy 不执行 Tool，不等待审批，不接触 Host/Session/Core。

### 6.5 Operation 与权限/执行组合

ToolOperation(action: str, resource: str | None, attributes: dict[str, JsonValue]) 表达具体工具可预先解析的实际操作。动作名称和资源语义由工具定义，不由框架枚举。Operation Resolver 可从有效参数及工具自身资源生成零或多个 Operation；可选 Operation Schema 描述其权限事实形状（供未来权限编辑器，非 LLM 参数 Schema）。绝大多数工具（包括普通 MCP）不需要二者；缺少 Operation 不代表无副作用。多 Operation 分别评估并合并，避免把不同操作的 action 与 resource 混为一谈；无 Operation 仍执行一次正常评估。

独立入口（如 evaluate_tool_policy）负责组合已准备的工具事实与当前 Policy。逻辑顺序为参数准备 → 权限判断 → 外部按 allow/ask/deny 路由 → 合法执行。参考 V2 _prepare：同一准备过程产生实际 Python 参数与对应 JSON 事实，连续权限判断与执行复用该准备结果，不重新执行 validator/default factory 或偷偷从原始 JSON 再解析出不同参数。具体最小数据结构和方法签名由 Coding Agent 结合可执行示例确定；不可用按 call_id 的隐式共享缓存解决。ainvoke 是底层直接执行能力而非自动审批入口；不可信 LLM 调用必须通过外部权限路由，不得把 deny/ask 当作 allow。权限异常不得回退为 allow。跨审批/挂起时重新确认有效参数、工具绑定、权限及相关资源事实的编排契约留 Phase 4；本阶段不实现审批等待/持久化或声称解决通用沙箱及 TOCTOU。实际资源与声明 Operation 一致由具体工具负责。

不引入 ApprovalMode、ToolContext、ToolHooks、ToolGroup、PolicyManager、OperationManager、注册中心、MCP/Skill 实现、实际文件/命令工具、Core Operator 适配或 Agent Workflow。详见阶段需求与验收。

## 7. Core 集成与 Agent 编排

*状态：待定义（Phase 4，等待 `autoagent-core` 演进后确定）。*

- 本节暂不定义具体接口与图结构，待 `autoagent-core` 稳定且 Phase 1–3 完成后再结合 Core 公开契约设计。

## 8. 长对话历史与上下文工程

*状态：待定义（Phase 5）。*

- 本节暂不定义具体数据结构与压缩策略，待前序阶段完成后再设计。
