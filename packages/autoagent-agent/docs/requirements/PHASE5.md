# AutoAgent Agent — Phase 5 MCP Integration

> 状态：已独立验收（2026-12-14），最终代码基线 `81bea5cf7825f501d2b5725234019dff7f1091a8`；见 [最终验收](../reviews/PHASE5-ACCEPTANCE.md)。
> 分支：agent-rebuild；设计基线 e38223242755eae245d7de0f71c41e48223aa677；Phase 1–4.2 已验收。实现前同步最新远程分支。
> 依据 DESIGN §6、§9、AD-013/015/016，根及包 AGENTS.md。

## 1. 目标与边界

直接使用官方 MCP Python SDK 2.x 的 Client，AutoAgent 仅实现 MCP Tool 到现有 Tool Protocol、LLMToolDefinition、LLMToolResult 的薄适配。官方 SDK 负责 MCP 协议、连接、传输、协商、认证及客户端回调；Host / Agent App 或 SDK 调用者负责创建/持有/关闭连接、配置、认证用户交互与持久化、重连、刷新与权限控制。不另建 MCPClient、Transport、Session、Manager、Registry、Backend、自动重连/Retry、Token Storage、OAuth Callback Server、事件或流式进度引擎。

- 借用已连接的官方 Client，不自动进入/退出它的 context，不启动后台任务、不修改 Client 配置或注册回调。调用者负责官方 SDK 的 AnyIO context 所有权、事件循环与请求生命周期。关闭/断线后不自动重连，调用者可以重新连接并重新发现工具。
- Stdio、Streamable HTTP、旧 SSE 使用官方支持的 transport，无任何 AutoAgent 传输配置模型。Resources、Prompts、Completion、Sampling/Elicitation/Roots、Logging、Progress、订阅、OAuth 等由官方 API 直接提供，不重复包装；后续 Context/Orchestration 按需组合。MCP Tasks 扩展、持久化请求恢复、Core Operator 包装不在本阶段。
- 不修改已验收 Models、Tools/Policy、Providers、FileTools、CommandTools 或 Core 契约。不引入内置 Rule/OperationResolver、产品默认策略或独立审批流程。按 AD-013 独立包测试，不创建临时 Core Workflow。
- V2 已有成熟实现可复用（§7），删除旧架构而非逐行照搬。预计少量数百行生产代码，不设 LOC 硬门槛。

## 2. 依赖与模块

在 autoagent-agent 的可选 extra mcp 中加入官方 `mcp>=2.3,<3`、`jsonschema>=4.23,<5`，以及实际直接导入的 `referencing>=0.31,<1`（V2 相同依赖方向）。以可安装的正式 2.x 版本及 uv.lock 实际 API 为准；若最低版本不支持所需官方接口，确认最小兼容版本并在报告解释，不做 v1/v2 双轨或自行重写协议，不绑定 FastMCP 第三方客户端。使用官方 SDK 自身 HTTP 类型，不要求与 Agent Provider 的 httpx Client 互换。不得升级无关依赖。

推荐目录：

```text
autoagent/agent/mcp/
  __init__.py
  tools.py
  _content.py
```

公开 MCPTool、load_mcp_tools；根 agent/__init__.py 保持轻量。仅使用 MCP 功能时才导入 optional SDK/validator；基础包无 extra 时仍可正常 import/use，缺少 extra 时给出明确安装提示。允许 TYPE_CHECKING 与前向注解；不增加自定义 SDK 类型 DTO。

## 3. 公共接口

```python
from mcp import Client
from mcp.types import Tool as RemoteTool

class MCPTool:
    def __init__(
        self,
        client: Client,
        remote_tool: RemoteTool,
        *,
        name: str | None = None,
    ) -> None: ...

    @property
    def definition(self) -> LLMToolDefinition: ...

    remote_name: str
    policies: list[ToolPolicy]
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...
    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...

async def load_mcp_tools(
    client: Client, *, prefix: str = "",
) -> list[MCPTool]: ...
```

RemoteTool 实际是官方 SDK 类型（锁定版本若使用 mcp_types.Tool，则直接使用官方导出），非新增 Model。MCPTool 结构化实现现有 Tool Protocol，不继承 FunctionTool，不将远端 Schema 转换成 Python 函数签名。每个工具独立空 policies、operation_resolver=None；允许外部按 Phase 3.3 普通方式绑定。ainvoke 不执行 policy evaluation，不改 evaluate_tool_policy。

### 3.1 定义与参数

- name 默认为远端 name，可选本地别名；保留 remote_name，调用始终使用它。description 和 input_schema 映射现有 definition.description/parameters，保留完整 JSON Schema，不自行平铺/重写 $defs/$ref、enum、组合 schema、required/additionalProperties。不要修改 SDK 返回的对象。必要的快照复制仅在构造时做，不逐次复制整份结果。
- 使用 jsonschema 的 validator_for/check_schema/validator（参考 V2），支持 Schema 声明的 draft 和本地引用；不自行实现 JSON Schema 或 Pydantic 转换。不隐式访问外部 $ref；使用 referencing 的离线 Registry，明确无法解析的引用错误。不得把合法额外字段、null、数组等内层值任意禁止，不注入默认值或强制类型转换。
- parse_arguments 检查 call.name 与本地 definition.name 的匹配、JSON object、有效 JSON 数值（拒绝 NaN/Infinity），重复键拒绝以避免歧义；按远端 Schema 验证后返回普通 dict。错误时抛出明确异常供现有 Policy 使用，ainvoke 将普通参数错误转为 is_error=True 的 LLMToolResult；未验证成功不得发起远端调用。无关的全局 FunctionTool 行为保持不变。
- 不预建 Tool Metadata 模型。官方 RemoteTool 的 output schema、annotations、meta 等仍可直接从原始发现 API 取得；不自动将 annotations 解释为权限或调用安全性。

### 3.2 调用

ainvoke 调用一次官方 `await client.call_tool(self.remote_name, arguments=arguments)`，结果转换见 §4。保留原 call_id 和本地 call.name；远端 is_error 如实映射。参数校验、SDK RPC/连接错误、内容转换失败按现有 FunctionTool 普通异常语义返回 is_error=True 及可读错误，避免把认证 Header/Token 等配置直接序列化到模型输出；取消正常传播，不捕获 BaseException 或吞掉 CancelledError。通信错误可能发生在远端执行之后，不承诺未执行或安全重试。

不额外 Retry、超时调度、重复工具调用或重连。官方 Client 自身处理的 InputRequired、协议定义的 HeaderMismatch 恢复等不属于新增业务重试，不应为禁用业务重试而绕过官方协议。进度和其他回调由调用者通过官方 API 使用，本阶段不增加 astream 或自定义 progress DTO。

### 3.3 发现

load_mcp_tools 使用官方 Client.list_tools(cursor=...) 取得 ListToolsResult.tools/next_cursor（按实际锁定版本公开 API），遍历至 next_cursor is None；保留远端顺序与原名称。检测重复 Cursor 防止无限循环，明确失败，不静默返回不完整列表；不设无业务依据的固定最大工具数/分页数。不实现缓存或后台自动刷新；刷新时调用者再次发现，官方 Client 的缓存由外部设置（可用 cache=None，若使用缓存则外部按官方刷新 API 控制）。prefix 拼接本地名称，不改变远端名称，返回普通 list[MCPTool]。用现有 ToolSet 处理名称冲突和工具增删/组合；不额外建立 Registry、过滤配置、命名空间或持久 ID。外部可直接过滤列表、构造别名 MCPTool；同一连接可供多个工具/并发调用使用，不引入全局锁。

## 4. 结果适配

使用现有 LLMToolResult(call_id, name, content, is_error, native)。content 只允许当前 TextContent/ImageContent/AudioContent/VideoContent。保留普通 Content 的顺序，不恢复 FileContent、AssetSource、URLSource、ToolOutput 或 structured_content 专用公共字段。

| MCP 内容 | AutoAgent 转换 |
| --- | --- |
| text | TextContent(text) |
| image | ImageContent(data=原 base64, mime_type) |
| audio | AudioContent(data=原 base64, mime_type) |
| embedded resource text | TextContent；保留 URI/mime 等必要来源信息于 native |
| embedded resource blob（image/audio/video MIME） | 对应已有多模态 Content，保留 base64 |
| resource_link | TextContent，描述 name/URI/mime/description；仅引用，不读取、不下载 |
| 其他合法二进制 resource | TextContent 说明原类型/URI/MIME 无法直接呈现；保留原始资源数据于 native，避免丢失；不把二进制 base64 当普通模型文本 |
| 未知/无效内容 | 明确转换错误，不静默丢弃或伪装为成功文本 |

使用官方类型属性或 model_dump(mode="json", by_alias=True) 读取协议字段，不解析未经 SDK 验证的原始协议。内容 annotations/meta 等必要原生信息可放入各 Content.native；结构化结果保留在 LLMToolResult.native["mcp"]["structuredContent"]，包括空对象（区分不存在与空）；当没有普通 content 且有 structuredContent 时，增加 JSON 文本使模型可见。普通 content 已存在时不重复追加同一结构化结果；外部仍可读 native。远端结果级 meta 等剩余有意义字段可置于同一 mcp native 字典，不重复保存普通文本或大块多模态 base64。不新增公共 metadata 字段或专用返回 DTO。对于未知资源、无内容错误等情况，提供明确可读诊断；合法空成功结果仍保持合法。Provider 对不支持的多模态按已经验收的现有处理，不改 Provider。

Resource link 与 embedded resource 的区别必须保留：前者不产生任何额外 MCP 请求、HTTP、文件读取或本地路径解析。不要执行返回内容中的命令或指令，不自动授权工具；它们只是工具数据。

## 5. 使用示例

```python
from mcp import Client, StdioServerParameters
from autoagent.agent.mcp import load_mcp_tools
from autoagent.agent.tools import ToolSet

params = StdioServerParameters(command="python", args=["server.py"])
async with Client(params) as client:
    discovered = await load_mcp_tools(client, prefix="demo_")
    tools = ToolSet(discovered)
    # 通过现有 LLMToolCall / Tool.ainvoke 调用；连接由调用者持有。
```

远程连接使用官方 streamable_http_client / sse_client 或官方 Client 的便利入口；官方 HTTP 客户端、Bearer Header/OAuth、超时和回调均由外部配置。多个连接可通过 ToolSet([...]) 组合，关闭一个连接不影响另一连接；重新发现后由调用者决定替换何种工具。真实 examples/mcp.py 使用本地无凭证 MCP Server、sys.executable 及跨平台路径，展示实际发现、调用、prefix 与 ToolSet 组合、官方 Client 生命周期；如文件名引发 SDK import shadowing，则使用 examples/mcp_tools.py。不要要求使用者先启动外部服务。

## 6. 验收与交付

包内真实 MCP Server 测试优先使用锁定版本官方 SDK server/transport；本地 stdio 与 loopback HTTP/SSE，使用真实 Client，不访问远程服务/账号，可靠释放子进程/HTTP server/task，避免固定端口与脆弱 sleep。测试替身仅用于精准构造分页/异常/转换边界。验证：

- 基础包无 extra 的 import/use，明确缺失依赖提示；安装 extra 后真实 MCP 发现/调用。无全局重型 import。
- Stdio、Streamable HTTP、旧 SSE 官方支持路径实际端到端发现及调用（不自研 transport）。官方 SDK 本身协议协商/认证/回调不重复做完整测试套件；最小验证借用外部连接即可。
- 多页与空列表、重复 Cursor、发现异常；别名/prefix、本地/自定义工具及多个连接 ToolSet 组合、冲突拒绝、外部刷新。关闭借用连接后不自动重连，关闭/删除 Tool 不关闭连接。
- Schema 原样、required/enum/oneOf/本地 $ref/合法 additionalProperties、无默认填充/类型转换、错误 JSON/非对象/重复键/非有限数字/外部引用不取网；parse_arguments 与 evaluate_tool_policy 组合，远端调用失败不重试，取消传播。
- text/image/audio/嵌入资源/链接/不支持二进制/structuredContent（含空对象）、原有 isError、RPC 异常、保留 call_id/name/native、无隐式资源访问；不能以测试为由扩展 Models。
- 无现有 Tool/Provider/Core 契约改动，无额外架构；实际 V2 复用清单及新增生产行数。

在既有 .github/workflows/sdk-cross-platform.yml 中增量加入 MCP extra 安装与测试/示例步骤，确保 Linux/macOS/Windows Python 3.12 上实际执行 MCP 测试而非因可选依赖未安装而全跳过。默认安装测试和带 extra 测试分别验证（例如独立 `uv run --package autoagent-agent --extra mcp pytest ...`，具体 uv 命令以 workspace extra 解析为准）；不把 extra 变成基础必装，不降低 Core 步骤或现有测试标准，Windows Core 独立待办按 AD-015 披露。

执行锁定依赖同步、Agent 包/隔离包（含 extra 与不含 extra）、workspace pytest、ruff check/format、uv build --package autoagent-agent、全部独立示例及实际三平台 CI。验证 wheel/sdist 包含新增模块和正确 extra 元数据；报告运行链接、版本、实际通过数及未验证项。不要求为薄适配层建立性能基准框架；若存在明显重复拷贝/验证开销则用小型可复现测量说明。

新增中文 docs/reports/REPORT-PHASE5-MCP.md，明确依赖锁定版本、实际官方 Client 使用方式、V2 函数级复用、删除架构、测试、跨平台与限制。仅实现本阶段，允许修改所需 pyproject.toml、uv.lock、既有 CI、包内测试/示例；不修改正式设计/需求/决策/路线图/审查/AGENTS.md，不自行宣布验收或合 main。

## 7. 源码参考（实现前必须阅读）

V2 固定提交 [63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp)，路径均为 autoagent/agent/mcp/：

| V2 源码 | 复用或调整 |
| --- | --- |
| [tools.py:27–80](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/tools.py#L27-L80) | _no_remote_schema、MCPTool 构造、Schema validator 与 definition；改为借用官方 Client、现有 Tool Protocol；删除 generation、旧 metadata DTO |
| [tools.py:81–140](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/tools.py#L81-L140) | _result/ainvoke 的参数检查、远端调用、结果转换；拆出 parse_arguments，复用当前 is_error/native 契约，去掉旧异常/结构化字段 |
| [content.py:21–62](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/content.py#L21-L62) 与 [96–103](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/content.py#L96-L103) | _raw/_binary/mcp_content/_resource 的类型转换；使用新 Text/Image/Audio/VideoContent 直接 data/mime 字段；不恢复 source/FileContent/ResourceResponse 类型 |
| [client.py:426–445](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/client.py#L426-L445) | _list/_list_on_sdk 分页与重复 Cursor 检查；去掉连接代次/自动管理及固定页数限制 |
| [client.py:525–550](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/client.py#L525-L550) | tools/_tools_from_descriptions 的批量适配、prefix；删除 include/exclude/别名映射配置框架，外部普通列表操作即可 |
| client.py 其他部分、registry.py、recovery.py、auth.py、storage.py、oauth_callback.py、callbacks.py、operations.py、streaming.py、config.py | 不移植；官方 Client/外部所有者负责 |

官方参考：[Python SDK](https://github.com/modelcontextprotocol/python-sdk)、[Client 源码](https://github.com/modelcontextprotocol/python-sdk/blob/main/src/mcp/client/client.py)（仅为导航，实际按 uv.lock 版本公开接口）。当前 Client.list_tools 返回 ListToolsResult，call_tool 返回 CallToolResult 并处理官方协议交互；不要照搬旧 v1 ClientSession API。其他框架参考 [LangChain MCP Adapters](https://github.com/langchain-ai/langchain-mcp-adapters) 的工具适配及 [OpenAI Agents SDK MCP](https://github.com/openai/openai-agents-python/tree/main/src/agents/mcp)，仅参考适配思路，不复制多服务管理、缓存、审批或兼容层。若参考源无法访问，报告实际情况，不伪称复用。
