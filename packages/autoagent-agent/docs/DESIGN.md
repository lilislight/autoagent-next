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
- `ToolSet` 集合边界与权限策略（`allow` / `ask` / `deny`）；具体执行与审批方式待设计

## 7. Core 集成与 Agent 编排

*状态：待定义（Phase 4）。Phase 1 起即使用当前 Core 进行业务数据集成验证。*

- 本节暂不定义具体接口与图结构，随前序阶段实际组合使用逐步确定，不等待全部 Recovery 功能完成。

## 8. 长对话历史与上下文工程

*状态：待定义（Phase 5）。*

- 本节暂不定义具体数据结构与压缩策略，待前序阶段完成后再设计。
