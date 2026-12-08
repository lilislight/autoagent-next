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

1. **模型与多模态契约（`models`）**：与具体 SDK 解耦、厂商中立的统一 LLM / Embedding / 多模态 / 流式 / 结构化输出数据模型。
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

`autoagent.agent.models` 定义一套**厂商中立、可序列化、面向多模态与多协议适配**的统一数据契约。该模块只表达数据与本地校验，不执行网络请求、SDK 调用、媒体下载/上传或工具执行；后续接入新 Provider（如 OpenAI、Anthropic、Google Gemini、DeepSeek 等）只需新增适配器，无需修改本层原型。

### 4.1 基础模型与序列化约定（`_base.py`）

- **`Model` 基类**：`frozen=True`、`extra="forbid"`、`validate_default=True`、`allow_inf_nan=False`。
- **类型安全与 JSON 互操作平衡**：
  - 不开启全局 `revalidate_instances="always"`，避免已构造的不可变实例（尤其是包含大体积 base64 的 `DataSource`）在组合进上层模型时被重复校验和重复解码。
  - 对标量字段使用显式严格类型（`StrictStr`、`NonEmpty`、`StrictInt`、`StrictBool`、`FiniteFloat`），拒绝 `bool` 隐式转 `int`/`float` 或 `int` 隐式转 `str`，同时保留 JSON `list` 到 `tuple`、有限 `int` 到 `float` 的自然反序列化能力，确保 `model_validate(obj.model_dump(mode="json"))` 与 `model_validate_json(...)` 均可直接无损往返。
  - 递归拒绝所有 `JsonValue` 容器中的 `NaN` / `Infinity`。
- **开放协议标识**：不写死单一厂商的协议枚举；协议字段统一为非空字符串 `protocol: NonEmpty`（例如 `"openai.responses"`、`"openai.chat_completions"`、`"anthropic.messages"`、`"google.genai"`）。
- **`StructuredContentModel`**：通过 `structured_content: JsonValue | None` 与 `structured_content_present: StrictBool` 显式保留“未提供结构化内容”与“显式返回 JSON `null`”的区别，保证经默认全量序列化后不丢失语义。

### 4.2 多模态来源与内容（`sources.py`、`content.py`）

- **来源抽象（`LLMSource`，按 `type` 判别）**：
  - `URLSource(url, mime_type=None)`：绝对 `http`/`https` URL（拒绝空白字符及非法主机/端口）。
  - `DataSource(data, mime_type)`：纯 Base64 数据与 `type/subtype` MIME 类型（构造时校验合法 Base64，不含 `data:` 前缀）。
  - `AssetSource(uri, mime_type=None)`：应用自管资源引用，由调用方负责生命周期与解析。
  - `ProviderSource(provider_id, file_id, mime_type=None)`：绑定到具体 Provider 连接的已上传文件引用。
- **`LLMNativeData(provider_id, protocol, payload)`**：保留特定协议无损解释或回放所需的原生载荷，解释与兼容性校验归属对应适配器。
- **内容块（`LLMContent`，按 `type` 判别，由消息与工具结果共享）**：
  - `TextContent(text, annotations=(), native=None)`
  - `ImageContent(source, detail=None, native=None)`
  - `AudioContent(source, transcript=None, native=None)`
  - `VideoContent(source, start_seconds=None, end_seconds=None, native=None)`（校验 `end_seconds > (start_seconds or 0)`）
  - `FileContent(source, filename=None, detail=None, native=None)`
  - `RefusalContent(text, native=None)`（仅允许出现在 `assistant` 消息中）
  - `LLMMediaContent`：`ImageContent | AudioContent | VideoContent | FileContent`。

### 4.3 平铺有序交互项（`items.py`）

单次请求的输入与单次响应的输出均为平铺有序项序列，以保留思考、文本、工具调用与厂商扩展项的精确顺序：

- `LLMMessage(role, content, id=None, native=None)`：`role` 为 `system` / `developer` / `user` / `assistant`，`content` 非空；`system`/`developer` 仅允许 `TextContent`，`RefusalContent` 仅允许在 `assistant` 中。
- `LLMToolCall(call_id, name, arguments, id=None, native=None)`：`arguments` 保持原始未解析字符串，不强迫适配器提前 `json.loads`。
- `LLMToolResult(call_id, name=None, content=(), structured_content=None, structured_content_present=False, is_error=False, tool_metadata={}, id=None, native=None)`：支持可选 `name`（满足 Gemini 等要求工具结果携带函数名的协议）以及多模态内容和结构化载荷。
- `LLMReasoning(text=None, summary=(), signature=None, encrypted_content=None, redacted=False, id=None, native=None)`：同时兼容明文思考、摘要、加密签名（Anthropic / Gemini）、不透明密文回放（OpenAI）及脱敏/隐藏思考块。
- `LLMProviderItem(provider_type, native, id=None)`：厂商专属项（如 hosted tool 活动），不自动伪装为本地 `LLMToolCall`。
- `LLMItem` 包含以上全部 5 类；`LLMOutputItem` 包含除 `LLMToolResult` 外的 4 类。

### 4.4 请求、响应与计量（`llm.py`）

- **工具声明与选择**：
  - `LLMToolDefinition(name, parameters, description=None, strict=None)`：`name` 为 `NonEmpty`（各厂商字符集/长度限制由对应适配器校验），`parameters` 必须为 `type == "object"` 的 JSON Schema。
  - `LLMToolChoice`：`"auto" | "none" | "required" | LLMNamedToolChoice(name=...)`。
- **推理与输出选项**：
  - `LLMReasoningOptions(enabled=None, effort=None, budget_tokens=None)`：统一表达开关、档位（如 OpenAI）与预算（如 Anthropic / Gemini）；禁止 `enabled=False` 与 `effort`/`budget_tokens` 矛盾组合。
  - `LLMOutputOptions(modalities=("text",), text_format=LLMTextFormat(), audio=None, image=None)`：输出模态支持 `"text" | "image" | "audio"`，去重且非空；提供 `audio` 或 `image` 选项时要求对应模态已声明。
  - `LLMTextOutputFormat`：`LLMTextFormat` | `LLMJsonFormat` | `LLMJsonSchemaFormat`（支持 `from_type(annotation)` 静态编译 Python 类型为对象 JSON Schema）。
  - `LLMProviderOptions(protocol, provider_id=None, values={})`：透传协议专属 JSON 选项，禁止覆盖规范化公共字段及客户端/凭证控制参数。
- **`LLMRequest`**：包含 `model`、`instructions`（顶层系统指令，支持 `str` 或非空 `tuple[TextContent, ...]`）、`input`（非空 `tuple[LLMItem, ...]`）、`streaming`、`routing`（纯应用层提示，绝不发往模型 API）、`reasoning`、`tools`、`tool_choice`、`parallel_tool_calls`、`max_output_tokens`、`temperature`、`top_p`、`stop_sequences`、`output_options`、`provider_options`。校验工具名唯一以及 `tool_choice` 与 `tools` 的一致性。
- **`LLMUsage`**：`input_tokens`、`output_tokens`、`total_tokens`、`reasoning_tokens`、`cache_read_tokens`、`cache_write_tokens`、`native`。
- **`LLMResponse`**：`model`、`output`、`finish_reason`（`"stop" | "tool_calls" | "length" | "content_filter" | "other"`）、`usage`、`provider_response_id`、`provider_metadata`。校验输出消息均为 `assistant`；提供 `.text`、`.tool_calls`、`.reasoning`、`.media` 属性以及 `.parse()` / `.validate_output()` 快捷方法。

### 4.5 流式观测契约（`streaming.py`）

采用按 `type` 判别的联合类型（Discriminated Union），保证静态类型收窄与清晰的消费语义：

- `LLMStreamDelta(type="delta", item_key, kind, delta, content_index=None)`：`kind` 支持 `"text" | "refusal" | "reasoning" | "reasoning_summary" | "tool_arguments" | "audio" | "audio_transcript"`。
- `LLMStreamItem(type="item", item_key, item)`：单个完整输出项就绪事件（适用于文本、工具调用、推理块、图像/音频等任意 `LLMOutputItem`）。
- `LLMStreamCompleted(type="completed", response)`：终态权威响应。
- `LLMStreamChunk = Annotated[LLMStreamDelta | LLMStreamItem | LLMStreamCompleted, Field(discriminator="type")]`。

增量与单项事件仅用于过程观测，**`LLMStreamCompleted.response` 是唯一权威结果**。

### 4.6 结构化输出与工具输出（`structured.py`、`tool.py`）

- `structured.py`：提供 `LLMStructuredOutputError`、`response_json`、`parse_response`、`validate_response`。仅在无拒绝内容、终态为 `stop` 且存在非空文本时解析；拒绝重复 JSON 键、非有限数及远程 JSON Schema `$ref` 解析，不做隐式自动修复。
- `tool.py`：提供 `ToolOutput(StructuredContentModel)`，承载工具返回的 `content`、`structured_content`、`is_error` 与 `tool_metadata`（尚未绑定 `call_id`）。

### 4.7 Embedding 契约（`embedding.py`）

- `EmbeddingItem(content: tuple[LLMContent, ...])`：显式封装单个多模态待向量化输入，避免与批量序列产生类型歧义。
- `EmbeddingRequest`：`model`、`input`（单条或批量文本、Token 序列、多模态 `EmbeddingItem`）、`dimensions`、`encoding_format`、`task_type`、`user`、`provider_options`（开放 `protocol`）。
- `EmbeddingVector`、`EmbeddingUsage`、`EmbeddingResponse`（校验向量索引从 `0` 连续递增且所有向量维度一致）。

## 5. Provider 适配层（`providers`）

*状态：待设计（Phase 2）。*

待细化内容：
- `LLMProvider` 与 `EmbeddingProvider` 抽象协议（`ainvoke` / `astream` / `aclose`）
- 统一错误体系与可重试语义分类
- 具体协议适配器（首批覆盖核心测试所需 1–2 个协议）与懒加载边界
- 生命周期归属原则（调用方拥有客户端生命周期，适配器不擅自持有全局状态）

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
