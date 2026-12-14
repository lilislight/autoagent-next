# Agent Phase 5 MCP Integration 实现报告

本次以远程 `agent-rebuild` 的 `675deff` 为基线，按 [PHASE5.md](../requirements/PHASE5.md)、[DESIGN.md §6、§9](../DESIGN.md) 与 [AD-013 / AD-015 / AD-016](../DECISIONS.md) 实现薄 MCP 工具适配层（`MCPTool`、`load_mcp_tools`），通过 `autoagent.agent.mcp` 导出，并将 MCP 相关依赖隔离为可选 `mcp` extra。代码实现提交为 `6e4227a`，已完成本地验证与三平台 GitHub Actions CI 实机验证。未修改正式设计、需求、决策、路线图、审查或 `AGENTS.md` 文档，未修改 `autoagent-core` 与已验收的 `Models`/`Providers`/`Tools`/`Policy` 公共契约。

## 1. 官方 MCP SDK 2.x 版本与直接使用方式

- **锁定版本**（`uv.lock` 实测解析结果）：
  - `mcp==2.3.0`（配套 `mcp-types==2.3.0`）
  - `jsonschema==4.26.0`
  - `referencing==0.37.0`
  - 随 `mcp` extra 引入的传递依赖包括 `httpx2==2.18.1`、`starlette==1.10.0`、`uvicorn==0.56.0` 等（`anyio==4.16.0`、`pydantic==2.14.4` 为基础包既有依赖）。
- **SDK 契约使用**：
  - 直接借用官方 `mcp.client.Client`（以及官方传输构造器 `StdioServerParameters`、`streamable_http_client`、`sse_client`）进行连接管理、工具列表拉取（`client.list_tools(cursor=...)`）与工具调用（`client.call_tool(name, arguments=...)`）。
  - 使用官方 `mcp.types`（`Tool`、`CallToolResult`、`ListToolsResult` 及内容块模型）和 `mcp.shared.exceptions.MCPError`。
  - 测试与独立示例直接使用官方 `mcp.server.mcpserver.MCPServer`（`run_stdio_async()`、`streamable_http_app()`、`sse_app()`）拉起真实本地 Stdio / Streamable HTTP / 旧 SSE MCP Server，无任何手写 MCPClient、Transport、Session、连接池或 v1/v2 双轨兼容代码。

## 2. V2 函数级源码复用与删除旧架构

逐一阅读了固定提交 [lilislight/AutoAgent@63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp) 中的 `tools.py`、`content.py`、`client.py`，直接复用并按 Phase 5 契约精简适配：

| V2 来源（`63a22a0`） | 实际复用与适配 |
| --- | --- |
| `tools.py:27–140`（`_no_remote_schema`、`_build_validator`、`_resolve_name`、`MCPTool`） | 复用 `Draft202012Validator` + 离线 `referencing.Registry(retrieve=_no_remote_schema)` 机制，禁止隐式访问外部远程 `$ref`（含 `http://`、`https://`、`file://` 等），同时支持本地 `#/$defs/...` 内部引用并保持远端 `inputSchema` 原样语义（不做强制类型转换或默认值填充）。补充严格 JSON 解析（拒绝重复键与 `NaN`/`Infinity` 非有限数值）与安全错误格式化（避免暴露鉴权 Header/Bearer Token）。`MCPTool` 直接实现现有 `Tool` Protocol（`definition`、`remote_name`、`policies`、`operation_resolver`、`parse_arguments`、`ainvoke`），`asyncio.CancelledError` 原样透传，保留 `prefix` 命名解析并改为按需懒导入 MCP/Schema 依赖。 |
| `content.py:21–62, 96–103`（`convert_call_tool_result` 及块转换） | 复用 `text`、`image`、`audio`、嵌入式 `resource`（文本、`image/*`、`audio/*`、`video/*`、通用二进制）、`resource_link`（转为纯文本元信息块，不隐式读取外部资源）及 `structuredContent` 语义；输出目标由 V2 的 `ToolOutput` / `FileContent` / `AssetSource` 精简为当前 `LLMToolResult` + `TextPart` / `BlobPart(InlineBytesSource)`。`structuredContent` 仅写入 `native["mcp"]["structuredContent"]`，仅当 `content` 为空时序列化为 JSON 文本兜底；空成功返回 `""`，空错误返回诊断文本，未知内容块与非法 base64 返回 `is_error=True`。 |
| `client.py:426–445, 525–550`（`list_tools` 分页游标与 `call_tool` 转发） | 在 `load_mcp_tools(client, *, prefix="")` 中复用分页游标推进与 `seen_cursors` 重复游标死循环检测，移除 V2 固定的 `max_listing_pages` 人为页数上限；在 `MCPTool.ainvoke` 中直接转发 `await client.call_tool(self._remote_name, arguments=payload)`。 |

**删除的 V2 旧架构**：

- 自建 `MCPClient` 与连接生命周期/重连/多传输封装（`client.py` 主体）
- `registry.py`（`MCPToolRegistry`、后台刷新、`tools/list_changed` 自动管理）
- `recovery.py`（自动业务重试与会话恢复）
- `auth.py`、`storage.py`、`oauth_callback.py`（OAuth 交互鉴权、PKCE、Token 持久化与本地回调服务）
- `callbacks.py`、`streaming.py`（sampling/elicitation/progress 回调桥接、`astream`）
- `operations.py`、`config.py`（权限规则引擎、Server 配置 DTO）
- `MCPResourceResponse`、`MCPPromptResponse`、Core Operator 包装（`as_operator`）、`ToolOutput`、`FileContent`/`AssetSource`/`URLSource` 与固定分页上限

## 3. 实现规模与依赖变化

- **新增生产源码**（`wc -l`）：
  - [packages/autoagent-agent/src/autoagent/agent/mcp/\_\_init\_\_.py](../../src/autoagent/agent/mcp/__init__.py)：5 行（仅导出 `MCPTool`、`load_mcp_tools`；顶层 `autoagent/agent/__init__.py` 未改动）
  - [packages/autoagent-agent/src/autoagent/agent/mcp/_content.py](../../src/autoagent/agent/mcp/_content.py)：186 行（`CallToolResult` 到 `LLMToolResult` 多模态与结构化内容转换）
  - [packages/autoagent-agent/src/autoagent/agent/mcp/tools.py](../../src/autoagent/agent/mcp/tools.py)：217 行（`MCPTool`、`load_mcp_tools`、懒加载检查、离线 JSON Schema 校验、分页与错误封装）
  - 生产源码合计 **408 行**。
- **测试、独立示例与 CI**：
  - [packages/autoagent-agent/tests/test_mcp_tools.py](../../tests/test_mcp_tools.py)：751 行（6 组测试：懒加载与缺省 extra 提示、真实 Stdio Server 全链路与 `ToolSet`/生命周期、真实 Streamable HTTP 与旧 SSE 多连接及调用方显式刷新、分页/空列表/重复游标/发现异常、复杂 Schema/离线 `$ref`/Policy/错误脱敏/取消透传、全类型多模态结果与 `structuredContent`）
  - [packages/autoagent-agent/examples/mcp_tools.py](../../examples/mcp_tools.py)：77 行（独立本地 Stdio MCP Server 示例，命名为 `mcp_tools.py` 以避免遮蔽 `mcp` SDK 导入）
  - [.github/workflows/sdk-cross-platform.yml](../../../../.github/workflows/sdk-cross-platform.yml)：增量更新（+18 / -6 行），覆盖三平台 base 安装、MCP extra 测试与 `mcp_tools.py` 示例，以及 Linux 无 extra 与带 `--extra mcp` 两种隔离包验证。
- **依赖变化**：
  - [packages/autoagent-agent/pyproject.toml](../../pyproject.toml)：仅新增 `[project.optional-dependencies]` 下的 `mcp = ["mcp>=2.3,<3", "jsonschema>=4.23,<5", "referencing>=0.31,<1"]`；核心 `dependencies` 无变化。
  - [uv.lock](../../../../uv.lock)：通过 `uv lock` 更新，锁定上述可选依赖及传递依赖（+529 行）。基础包未安装 `mcp` extra 时，`import autoagent.agent`、`import autoagent.agent.mcp` 均正常工作；实际调用 `load_mcp_tools` 或实例化 `MCPTool` 时抛出明确 `ImportError` 并提示安装 `autoagent-agent[mcp]`。

## 4. 本地验证结果（Linux）

测试环境：Linux x86_64（`Linux-7.0.0-44-generic-x86_64-with-glibc2.43`）、CPython `3.12.16`、`uv 0.13.12`，对应提交 `6e4227a`。

| 验证项 | 命令 | 实际结果 |
| --- | --- | --- |
| 工作区基础同步 | `uv sync --locked --all-packages` | 通过（不含 `mcp` extra） |
| 基础 Agent 包测试（无 `mcp` extra） | `uv run pytest -rs packages/autoagent-agent/tests` | **85 passed, 6 skipped**（1 项 Windows 专属 + 5 项需 `mcp` extra；`test_lazy_imports_and_missing_extra_hint` 实测通过） |
| Agent 包测试（含 `mcp` extra） | `uv run --locked --package autoagent-agent --extra mcp pytest -rs packages/autoagent-agent/tests` | **90 passed, 1 skipped**（6 项 MCP 测试全部通过，仅跳过 1 项 Windows 专属测试） |
| 隔离包测试（无 extra） | `uv run --isolated --locked --package autoagent-agent --no-dev --with pytest --with pytest-asyncio pytest -rs packages/autoagent-agent/tests` | **85 passed, 6 skipped** |
| 隔离包测试（含 `mcp` extra） | `uv run --isolated --locked --package autoagent-agent --extra mcp --no-dev --with pytest --with pytest-asyncio pytest -rs packages/autoagent-agent/tests` | **90 passed, 1 skipped** |
| 工作区全量测试 | `uv run --locked pytest -rs` | **916 passed, 1 skipped** |
| 全部 6 个独立示例 | `models.py`、`providers.py`、`tools.py`、`file_tools.py`、`commands.py` + `--extra mcp` 运行 `mcp_tools.py` | 全部 6 个通过 |
| Lint | `uv run ruff check .` | `All checks passed!` |
| Format（全仓 Python） | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples packages/autoagent-agent/benchmarks packages/autoagent-core/src packages/autoagent-core/tests` | **110 files already formatted**（`uv run ruff format --check .` 仅报告既有只读 Markdown 文档的代码块格式差异，未改动只读文档） |
| 包构建与元数据校验 | `uv build --package autoagent-agent` | sdist 与 wheel 构建成功；校验包含 `autoagent/agent/mcp/{__init__,tools,_content}.py` 与 `py.typed`，无 `autoagent/__init__.py`，wheel `METADATA` 正确声明 `Provides-Extra: mcp` 及 3 条 `extra == 'mcp'` 依赖 |

## 5. 三平台 GitHub Actions CI 实机验证

- **Workflow Run**（提交 `6e4227a`）：[Run 49269686299](https://github.com/lilislight/autoagent-next/actions/runs/49269686299)

| 平台与 Runner 环境 | Job 链接与结论 | Agent 基础测试（无 extra） | 独立基础示例（5 个） | MCP extra 测试与示例（`--extra mcp`） | Core 包测试（826 项） | 跳过项与说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `ubuntu-latest` · `Linux-7.0.0-1020-azure-x86_64-with-glibc2.43` · Python `3.12.16` · `uv 0.13.15` | [Job 151584430267](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430267) · **通过（51s）** | **85 passed, 6 skipped** | 全部 5 个通过 | **6 passed** + `mcp_tools.py` 通过 | **826 passed** | 基础环境跳过 1 项 Windows 专属测试与 5 项 `mcp` extra 测试；Linux 附加步骤中无 extra 隔离 **85 passed / 6 skipped**、有 extra 隔离 **90 passed / 1 skipped**、全仓 **916 passed / 1 skipped**、lint/format/build 全通过 |
| `macos-latest` · `macOS-26.7.3-arm64-arm-64bit` · Python `3.12.10` · `uv 0.13.15` | [Job 151584429675](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584429675) · **通过（23s）** | **85 passed, 6 skipped** | 全部 5 个通过 | **6 passed** + `mcp_tools.py` 通过 | **826 passed** | 同 Linux（1 项 Windows 专属 + 5 项基础环境 `mcp` extra 跳过；MCP 步骤中 6 项 MCP 测试与示例全部实跑通过） |
| `windows-latest` · `Windows-2025Server-10.0.26100-SP0` · Python `3.12.10` · `uv 0.13.15` | [Job 151584430492](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430492) · **失败（53s，仅 Core 步骤失败）** | **85 passed, 6 skipped** | 全部 5 个通过 | **6 passed** + `mcp_tools.py` 通过 | **825 passed, 1 failed** | 基础环境跳过 1 项 POSIX 进程组专属测试与 5 项 `mcp` extra 测试；MCP 步骤中 Stdio / Streamable HTTP / SSE 全部 6 项测试与 `mcp_tools.py` 均通过 |

**已确认的独立既有问题（不在 Phase 5 范围，未改动 `autoagent-core`）**：

- `windows-latest` 上 `packages/autoagent-core/tests/test_subworkflow.py:784` 复现 [AD-015](../DECISIONS.md) 已记录的既有 Windows `time.monotonic_ns()` 滴答粒度问题（`AssertionError: assert 0 > 0`），导致 `windows-latest` Job 整体标红；Agent 基础测试、5 个基础示例、全部 6 项 MCP 测试及 `examples/mcp_tools.py` 在 Windows 上均已绿色通过。

## 6. 限制、未验证事项与后续说明

- **已确认范围边界（按 DESIGN §9 / AD-016 留给调用方或官方 SDK）**：连接建立与关闭、断线重连、自动重试、OAuth 交互与 Token 持久化、MCP Tasks、sampling/elicitation/progress 回调、`tools/list_changed` 自动刷新、外部 Resource Link 抓取以及 Core Operator 包装均不在此薄适配层内实现。
- **未验证事项**：
  - 未针对公网第三方远程 MCP Server、真实 TLS 证书链路或交互式 OAuth 2.x 鉴权端点执行在线集成测试（单元测试与 CI 遵循隔离原则，均使用本地真实 `MCPServer` 与回环网络验证 Stdio、Streamable HTTP 与旧 SSE）。
  - 未针对超大规模工具列表或大体积二进制多模态响应做专门基准压测（本阶段非性能敏感架构重构）。
- **状态说明**：代码、测试、示例、三平台 CI 与本报告已推送至 `agent-rebuild`，未修改正式设计/需求/决策/路线图文档，未合并 `main`，等待 Review Agent 审查及项目负责人最终验收。
