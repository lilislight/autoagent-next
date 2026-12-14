# Agent Phase 5 MCP Integration 实现报告

## 审查修复与复验（基于 `c18ab2a`，修复提交 `81bea5c`）

对照 [PHASE5-REVIEW.md](../reviews/PHASE5-REVIEW.md) 完成 F1–F3 最小范围修复、确认官方 SDK 2.3.0 的 Base64 验证边界、消除内容转换中的重复逐块 `deepcopy`、补充针对性回归测试，并纠正首轮报告中与源码不一致的描述。未新增架构或依赖，未修改 `pyproject.toml`、`uv.lock`、`autoagent-core`、已验收 `Models`/`Providers`/`Tools`/`Policy` 公共契约及只读正式文档。

### 1. F1–F3 修复、Base64 边界与重复拷贝消除

| 项目 | 修复与确认内容 | 针对性回归 |
| --- | --- | --- |
| F1 · JSON 指数溢出非有限浮点数 | 在 [tools.py](../../src/autoagent/agent/mcp/tools.py) 新增 `_parse_finite_float`（`float(raw)` + `math.isfinite` 检查）并传给 `json.loads(..., parse_float=_parse_finite_float, parse_constant=_reject_non_finite)`，拒绝 `1e400` / `-1e400` 及嵌套数组/对象中的指数溢出非有限浮点；不限制大整数范围（走 `parse_int`），不引入 `Decimal` 或自定义 JSON 引擎。 | `test_non_finite_float_overflow_and_recursive_schema_validation`：覆盖 `1e400`、`-1e400`、嵌套数组/对象在 `parse_arguments`、`evaluate_tool_policy`（确认 Policy 从未收到 `inf`）与 `ainvoke`（`is_error=True`、保留 `call_id`/`name`、零远端调用）；同时验证 `-2.5e-4`、`1e10`、`10**100` 正常通过。 |
| F2 · JSON Schema 验证运行期普通异常 | 在 `MCPTool.parse_arguments` 中捕获 `self._validator.iter_errors(raw_args)` 除 `Unresolvable` 外的普通 `Exception` 并包装为 `RuntimeError("Cannot validate tool arguments against schema (...): ...") from exc`（与参数不匹配 `ValueError("Invalid tool arguments: ...")` 明确区分）；在 `MCPTool.ainvoke` 参数校验边界统一捕获 `JSONDecodeError`、`ValueError`、`RuntimeError` 及其他普通 `Exception`（不捕获 `BaseException`，确保 `CancelledError` 原样传播），返回保留原 `call_id`/`name` 的 `is_error=True` 且零远端调用；不禁止合法递归 Schema。 | `test_non_finite_float_overflow_and_recursive_schema_validation`：验证自引用死循环 Schema（`{"$ref": "#/$defs/loop"}`）通过 `check_schema` 后在 `parse_arguments` 抛出 `RuntimeError`（`__cause__` 为 `RecursionError`）并在 `ainvoke` 返回 `is_error=True` 且零远端调用；验证合法递归树形 `$ref` Schema 在正确嵌套数据下成功并在类型错误时按 `Invalid tool arguments` 失败。 |
| F3 · Embedded Resource 内外层 `native` 元信息覆盖 | 在 [_content.py](../../src/autoagent/agent/mcp/_content.py) 新增 `_embedded_native`，统一三种嵌入资源（text、media blob、其他二进制）的 `native` 结构为 `{"resource": <内层元信息>, **block_extra}`：内层 `resource` 的 `uri`/`mimeType`/`_meta` 等固定置于 `native["resource"]`（text 资源排除 `text`，media 资源排除 `blob`，不可直接呈现的二进制资源保留完整 `resource`），外层 `EmbeddedResource` 的 `annotations`/`_meta` 等置于 `native` 顶层（`block_extra` 已排除 `type` 与 `resource`），两层互不覆盖且不重复文本或媒体 base64。 | `test_result_content_conversion_all_variants_and_structured_content`（#7）：覆盖 text、image/png、application/pdf 三类嵌入资源同时携带不同内层 `resource._meta` 与外层 `_meta`/`annotations`，验证两层完整保留且无冗余文本/媒体 base64。 |
| Base64 验证边界（实测确认） | 实测锁定版本 `mcp==2.3.0`（`mcp-types==2.3.0`）的 `ImageContent.data`、`AudioContent.data`、`BlobResourceContents.blob` 及本仓 `autoagent.agent.models` 的 `ImageContent`/`AudioContent`/`VideoContent` 均仅声明为 `str` 且不做 Base64 校验（`model_validate` 接受 `"not!!!valid***base64"`）；官方 `mcp.server.mcpserver.Image` 使用标准 `base64.b64encode(...).decode()`，下游 Provider 直接拼入 `data:{mime};base64,{data}`。据此在 `_content.py` 新增零拷贝 `_validate_base64`（`len(value) % 4 == 0` + ASCII 正则 `[A-Za-z0-9+/]*={0,2}` `fullmatch`），既避免把非法非 base64 数据当作有效成功内容，又不调用 `b64decode` 分配大块临时字节缓冲，也不引入图片/音频格式探测或 MIME 识别框架。 | `test_result_content_conversion_all_variants_and_structured_content`（#8）：验证非法字符、非法长度、非法填充及尾随换行在 `image`、`audio`、嵌入媒体资源与嵌入二进制资源上均转为 `is_error=True` 明确错误。 |
| 重复逐块 `deepcopy` 消除 | 在 `_content.py` 将内部逻辑拆为 `_convert_block(block: dict[str, Any])`，`convert_call_tool_result` 直接复用 `_raw_dict(result)` 已生成的私有临时字典树（`model_dump(mode="json", by_alias=True, exclude_none=True)` 或单次 `deepcopy`），不再逐块重复 `deepcopy`。独立入口 `convert_content_block(value)` 仍保持 `_raw_dict(value)` 隔离调用方对象。 | 全量内容转换与多模态测试均通过。 |

- **修复后源码规模**（`wc -l`）：
  - [packages/autoagent-agent/src/autoagent/agent/mcp/\_\_init\_\_.py](../../src/autoagent/agent/mcp/__init__.py)：5 行
  - [packages/autoagent-agent/src/autoagent/agent/mcp/_content.py](../../src/autoagent/agent/mcp/_content.py)：214 行
  - [packages/autoagent-agent/src/autoagent/agent/mcp/tools.py](../../src/autoagent/agent/mcp/tools.py)：235 行
  - 生产源码合计 **454 行**；[tests/test_mcp_tools.py](../../tests/test_mcp_tools.py) 1,011 行（7 组测试）；[examples/mcp_tools.py](../../examples/mcp_tools.py) 77 行。

### 2. 修复后本地复验结果（Linux，提交 `81bea5c`）

测试环境：Linux x86_64（`Linux-7.0.0-44-generic-x86_64-with-glibc2.43`）、CPython `3.12.16`、`uv 0.13.12`。

| 验证项 | 命令 | 实际结果 |
| --- | --- | --- |
| 工作区基础同步 | `uv sync --locked --all-packages` | 通过（不含 `mcp` extra） |
| 基础 Agent 包测试（无 `mcp` extra） | `uv run pytest -rs packages/autoagent-agent/tests` | **85 passed, 7 skipped**（1 项 Windows 专属 + 6 项需 `mcp` extra；`test_lazy_imports_and_missing_extra_hint` 通过） |
| Agent 包测试（含 `mcp` extra） | `uv run --locked --package autoagent-agent --extra mcp pytest -rs packages/autoagent-agent/tests` | **91 passed, 1 skipped**（7 项 MCP 测试全部通过，仅跳过 1 项 Windows 专属测试） |
| 隔离包测试（无 extra） | `uv run --isolated --locked --package autoagent-agent --no-dev --with pytest --with pytest-asyncio pytest -rs packages/autoagent-agent/tests` | **85 passed, 7 skipped** |
| 隔离包测试（含 `mcp` extra） | `uv run --isolated --locked --package autoagent-agent --extra mcp --no-dev --with pytest --with pytest-asyncio pytest -rs packages/autoagent-agent/tests` | **91 passed, 1 skipped** |
| 工作区全量测试 | `uv run --locked pytest -rs` | **917 passed, 1 skipped** |
| 全部 6 个独立示例 | `models.py`、`providers.py`、`tools.py`、`file_tools.py`、`commands.py` + `--extra mcp` 运行 `mcp_tools.py` | 全部 6 个通过 |
| Lint & Format（全仓 Python） | `uv run ruff check .` 与全仓 110 个 Python 文件 `ruff format --check` | `All checks passed!` / **110 files already formatted**（`ruff format --check .` 仅报告既有只读 Markdown 文档的代码块格式差异，未改动只读文档） |
| 包构建与元数据校验 | `uv build --package autoagent-agent` | sdist 与 wheel 构建成功；包含 `autoagent/agent/mcp/{__init__,tools,_content}.py` 与 `py.typed`，无 `autoagent/__init__.py`，wheel `METADATA` 声明 `Provides-Extra: mcp` 与 3 条 `extra == 'mcp'` 依赖 |

### 3. 修复后三平台 GitHub Actions CI 实机验证（提交 `81bea5c`）

- **Workflow Run**：[Run 49275269400](https://github.com/lilislight/autoagent-next/actions/runs/49275269400)

| 平台与 Runner 环境 | Job 链接与结论 | Agent 基础测试（无 extra） | 独立基础示例（5 个） | MCP extra 测试与示例（`--extra mcp`） | Core 包测试（826 项） | 跳过项与说明 |
| --- | --- | --- | --- | --- | --- | --- |
| `ubuntu-latest` · `Linux-7.0.0-1020-azure-x86_64-with-glibc2.43` · Python `3.12.16` · `uv 0.13.15` | [Job 151603662244](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603662244) · **通过（49s）** | **85 passed, 7 skipped** | 全部 5 个通过 | **7 passed** + `mcp_tools.py` 通过 | **826 passed** | Linux 附加步骤：无 extra 隔离 **85 passed / 7 skipped**、有 extra 隔离 **91 passed / 1 skipped**、全仓 **917 passed / 1 skipped**、lint/format/build 全通过 |
| `macos-latest` · `macOS-26.7.3-arm64-arm-64bit` · Python `3.12.10` · `uv 0.13.15` | [Job 151603661700](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603661700) · **通过（37s）** | **85 passed, 7 skipped** | 全部 5 个通过 | **7 passed** + `mcp_tools.py` 通过 | **826 passed** | 基础环境跳过 1 项 Windows 专属 + 6 项 `mcp` extra；MCP 步骤 7 项测试与示例全通过 |
| `windows-latest` · `Windows-2025Server-10.0.26100-SP0` · Python `3.12.10` · `uv 0.13.15` | [Job 151603662344](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603662344) · **失败（44s，仅 Core 步骤失败）** | **85 passed, 7 skipped** | 全部 5 个通过 | **7 passed** + `mcp_tools.py` 通过 | **824 passed, 2 failed** | 基础环境跳过 1 项 POSIX 进程组专属 + 6 项 `mcp` extra；MCP 步骤 Stdio / Streamable HTTP / SSE 全部 7 项测试与 `mcp_tools.py` 均通过 |

**已确认的独立既有 Core 问题（不在 Phase 5 范围，未改动 `autoagent-core`）**：

- `windows-latest` 在本轮 Core 步骤复现两处 [AD-015](../DECISIONS.md) 已记录的 Windows 时钟/超时粒度问题：`packages/autoagent-core/tests/test_stream.py:292`（`AssertionError: assert ['iterate', 'closed', 'finish'] == ['iterate', 'closed']`）与 `packages/autoagent-core/tests/test_subworkflow.py:784`（`AssertionError: assert 0 > 0`），导致 `windows-latest` Job 整体标红；Agent 基础测试、5 个基础示例、7 项 MCP 测试与 `examples/mcp_tools.py` 在三平台上均全部绿色通过。

---

## 首轮实现与核正记录（基线 `675deff`，初版提交 `6e4227a`）

以下保留首轮实现及依赖/复用说明，并已按 [PHASE5-REVIEW.md §3](../reviews/PHASE5-REVIEW.md) 核正与实际源码不一致的表述。

### 1. 官方 MCP SDK 2.x 版本与直接使用方式

- **锁定版本**（`uv.lock` 实测解析结果）：
  - `mcp==2.3.0`（配套 `mcp-types==2.3.0`）
  - `jsonschema==4.26.0`
  - `referencing==0.37.0`
  - 随 `mcp` extra 引入的传递依赖包括 `httpx2==2.18.1`、`starlette==1.10.0`、`uvicorn==0.56.0` 等（`anyio==4.16.0`、`pydantic==2.14.4` 为基础包既有依赖）。
- **SDK 契约使用**：
  - 直接借用官方 `mcp.client.Client`（以及官方传输构造器 `StdioServerParameters`、`streamable_http_client`、`sse_client`）进行连接管理、工具列表拉取（`client.list_tools(cursor=...)`）与工具调用（`client.call_tool(name, arguments=...)`）。
  - 使用官方 `mcp.types`（`Tool`、`CallToolResult`、`ListToolsResult` 及内容块模型）和 `mcp.shared.exceptions.MCPError`。
  - 测试与独立示例直接使用官方 `mcp.server.mcpserver.MCPServer`（`run_stdio_async()`、`streamable_http_app()`、`sse_app()`）拉起真实本地 Stdio / Streamable HTTP / 旧 SSE MCP Server，无任何手写 MCPClient、Transport、Session、连接池或 v1/v2 双轨兼容代码。

### 2. V2 函数级源码复用与删除旧架构（已按实际源码核正）

逐一阅读了固定提交 [lilislight/AutoAgent@63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp) 中的 `tools.py`、`content.py`、`client.py`，实际复用与适配如下：

| V2 来源（`63a22a0`） | 实际复用与适配 |
| --- | --- |
| `tools.py:27–80`（`_no_remote_schema`、`MCPTool.__init__`） | 复用 `jsonschema.validators.validator_for(schema)` + `check_schema(schema)` + 离线 `referencing.Registry(retrieve=_no_remote_schema)` 机制，按 Schema 声明的 draft 进行离线校验并禁止隐式访问外部远程 `$ref`，保留完整远端 `inputSchema` 原样语义（不平铺重写、不强制类型转换、不注入默认值），保留 `remote_name` 与本地别名 `name`。改为借用官方 `Client`、实现当前 `Tool` Protocol（`definition`、`remote_name`、`policies`、`operation_resolver`），删除连接代次 `generation` 与旧 `metadata` DTO，并将 MCP/Schema 依赖改为按需懒加载。 |
| `tools.py:81–140`（`MCPTool._result`、`MCPTool.ainvoke`） | 复用重复 JSON 键拒绝（对应 V2 引用的 `_unique_object`）、非有限数值拒绝（修补 F1 后同时覆盖 `parse_constant` 与 `parse_float`）、`iter_errors` 参数错误格式化、单次 `call_tool` 调用与结果转换。拆出 `parse_arguments(call: LLMToolCall) -> dict[str, Any]` 供现有 `evaluate_tool_policy` 使用；`ainvoke` 复用现有 `LLMToolResult(..., is_error=True)` 语义，补充 HTTP 异常脱敏（避免泄露 Header/Token）并透传 `asyncio.CancelledError`；去掉旧 `ToolExecutionError`/`ToolOutputError` 与 `astream`。 |
| `content.py:21–67, 96–103`（`_raw`、`_binary`、`mcp_content`、`content_metadata`、`_resource`） | 复用 `model_dump(mode="json", by_alias=True, exclude_none=True)` 读取、按 MIME 前缀区分多模态二进制、以及 `text`/`image`/`audio`/嵌入式 `resource`/`resource_link` 的类型转换思路；输出直接映射为当前 `LLMToolResult` 与 `TextContent`/`ImageContent`/`AudioContent`/`VideoContent`（不恢复 V2 的 `FileContent`/`AssetSource`/`URLSource`/`DataSource`/`MCPResourceResponse`）。`structuredContent` 置于 `native["mcp"]["structuredContent"]`，仅在 `content` 为空时序列化 JSON 文本兜底；合法空成功结果返回 `content=[]`（`is_error=False`），空错误返回可读诊断文本；修补 F3 后嵌入资源采用与 V2 `content_metadata` 一致的 `native["resource"]` 嵌套结构保留内外层元信息，并新增零拷贝 Base64 校验。 |
| `client.py:426–445`（`_list`、`_list_on_sdk`）与 `525–550`（`tools`、`_tools_from_descriptions`） | 在 `load_mcp_tools(client, *, prefix="")` 中复用分页游标推进与 `seen_cursors` 重复游标检测，移除 V2 固定 `max_listing_pages` 页数上限与连接代次检查；保留 `prefix` 本地名称拼接并返回普通 `list[MCPTool]`，去掉 `include`/`exclude`/`names` 过滤配置框架与内建 `ToolSet` 包装。 |

**删除的 V2 旧架构**：

- 自建 `MCPClient` 与连接生命周期/重连/多传输封装（`client.py` 主体）
- `registry.py`（`MCPToolRegistry`、后台刷新、`tools/list_changed` 自动管理）
- `recovery.py`（自动业务重试与会话恢复）
- `auth.py`、`storage.py`、`oauth_callback.py`（OAuth 交互鉴权、PKCE、Token 持久化与本地回调服务）
- `callbacks.py`、`streaming.py`（sampling/elicitation/progress 回调桥接、`astream`）
- `operations.py`、`config.py`（权限规则引擎、Server 配置 DTO）
- `MCPResourceResponse`、`MCPPromptResponse`、Core Operator 包装（`as_operator`）、`ToolOutput`、`FileContent`/`AssetSource`/`URLSource` 与固定分页上限

### 3. 依赖与 CI 变化

- [packages/autoagent-agent/pyproject.toml](../../pyproject.toml)：仅新增 `[project.optional-dependencies]` 下的 `mcp = ["mcp>=2.3,<3", "jsonschema>=4.23,<5", "referencing>=0.31,<1"]`；基础包 `dependencies` 无变化。
- [uv.lock](../../../../uv.lock)：通过 `uv lock` 更新锁定上述可选依赖及传递依赖；基础包未安装 `mcp` extra 时 `import autoagent.agent`、`import autoagent.agent.mcp` 均正常工作，实际调用 `load_mcp_tools` / `MCPTool` 时抛出明确 `ImportError` 提示安装 `autoagent-agent[mcp]`。
- [.github/workflows/sdk-cross-platform.yml](../../../../.github/workflows/sdk-cross-platform.yml)：增量覆盖三平台 base 安装、`--extra mcp` 测试与 `examples/mcp_tools.py`，以及 Linux 无 extra / 带 `--extra mcp` 双隔离包验证。
- 首轮三平台 CI 历史记录（提交 `6e4227a`）：[Run 49269686299](https://github.com/lilislight/autoagent-next/actions/runs/49269686299)（[Linux](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430267) 通过、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584429675) 通过、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430492) Agent 与 MCP 全通过、仅 Core `test_subworkflow.py:784` 失败）。

### 4. 限制、未验证事项与后续说明

- **已确认范围边界（按 DESIGN §9 / AD-016 留给调用方或官方 SDK）**：连接建立与关闭、断线重连、自动重试、OAuth 交互与 Token 持久化、MCP Tasks、sampling/elicitation/progress 回调、`tools/list_changed` 自动刷新、外部 Resource Link 抓取以及 Core Operator 包装均不在此薄适配层内实现。
- **未验证事项**：
  - 未针对公网第三方远程 MCP Server、真实 TLS 证书链路或交互式 OAuth 2.x 鉴权端点执行在线集成测试（单元测试与 CI 遵循隔离原则，均使用本地真实 `MCPServer` 与回环网络验证 Stdio、Streamable HTTP 与旧 SSE）。
  - 未针对超大规模工具列表或大体积二进制多模态响应做专门基准压测（本阶段非性能敏感架构重构）。
- **状态说明**：修复提交 `81bea5c`、三平台 CI [Run 49275269400](https://github.com/lilislight/autoagent-next/actions/runs/49275269400) 与本更新报告已推送至 `agent-rebuild`，未修改正式设计/需求/决策/路线图文档，未合并 `main`，等待 Review Agent 复审及项目负责人最终验收。
