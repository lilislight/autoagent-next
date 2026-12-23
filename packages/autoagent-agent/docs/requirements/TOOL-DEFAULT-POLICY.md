# AutoAgent Agent — Tool `default_policy` 归属调整（Phase 3.3 / 5 增量需求）

> 状态：负责人已确认设计（2026-12-23），待实现与验收。
> 分支：`agent-rebuild`；需求基线 `4d9eb910e8d0b84db3e280f67f3e4d9081c98fa7`（Phase 1–6 已验收）。
> 依据：`DESIGN.md` §6.2–6.3、§6.8、§9，`AD-022`，根及包 `AGENTS.md`。
> 本文件为增量契约，保留历史 `PHASE3.3.md` 与 `PHASE5.md` 原貌，仅替代其中关于 `default_policy` 绑定位置与 `MCPTool` 构造策略参数的相关条款。

## 1. 背景与目标

在 Phase 7/8 Agent 编排设计中确认：**所有工具级权限策略（包含工具自身规则 `policies` 与兜底默认策略 `default_policy`）均应直接归属在 `Tool` 实例上，而不应放在上层编排配置（如 `AgentDeps`）中。** 即便是通过 MCP 动态加载的外部工具，其默认权限（例如默认 `ask`）也应在加载或组装工具时直接绑定到对应的 `MCPTool` 上；运行期间外部如需修改某个工具的权限，可直接修改 `ToolSet` 中具体 `Tool` 对象的 `policies` 或 `default_policy`。

同时保留 `evaluate_tool_policy(..., default_policy=...)` 可选参数作为单次求值覆写入口，确保已有 Phase 3.3 调用方与测试 100% 向后兼容。

## 2. 公开接口变更

### 2.1 `Tool` Protocol 与 `FunctionTool`（`tools/base.py`、`tools/function.py`）

```python
class Tool(Protocol):
    @property
    def definition(self) -> LLMToolDefinition: ...

    policies: list[ToolPolicy]
    default_policy: ToolPolicy | None
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...
    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...
```

- `FunctionTool.__init__` 增加可选 keyword-only 参数 `default_policy: ToolPolicy | None = None`，保存为公开可变属性 `self.default_policy`；与 `policies`、`operation_resolver` 一样支持运行期动态替换或置 `None`。
- `@tool` 保持现有无参直接装饰形式，不扩展参数化装饰器；装饰得到的 `FunctionTool` 默认 `default_policy=None`，可通过属性直接赋值。
- `FileTools`、`CommandTools` 底层复用 `FunctionTool`，自动拥有 `default_policy = None`；本增量不向内置工具添加默认业务安全策略。
- `ToolSet` 保持纯集合语义不变（`AD-006`/`AD-007`），不在 `ToolSet` 上增加策略字段或权限管理 API。

### 2.2 `evaluate_tool_policy`（`tools/policy.py`）

```python
async def evaluate_tool_policy(
    tool: Tool,
    call: LLMToolCall,
    *,
    context: Mapping[str, Any] | None = None,
    default_policy: ToolPolicy | None = None,
) -> ToolDecision: ...
```

求值优先级与行为更新如下：

1. 确定本次生效的默认策略：`effective_default = default_policy if default_policy is not None else tool.default_policy`。
   - 显式传入调用方 `default_policy` 时，优先覆盖 `tool.default_policy`；
   - 未传入（或为 `None`）时，自动读取 `tool.default_policy`。
2. **快速路径不变**：当 `not tool.policies and effective_default is None` 时，直接返回 `ToolDecision(action="allow")`，跳过 `parse_arguments` 与 `operation_resolver`。
3. 其他情况与 Phase 3.3 完全一致：解析参数一次 → 调用可选 `operation_resolver` 一次 → 依次串行评估 `tool.policies` 并按 `deny > ask > allow` 合并 → 若全部未匹配（返回 `None` 或 `tool.policies` 为空），执行 `effective_default` 一次；若 `effective_default` 返回 `None`，抛出 `ValueError`；若无 `effective_default`，最终回退 `ToolDecision(action="allow")`。
4. 保留全部异常传播、取消传播、无锁实时读取与 `ainvoke` 不隐式求值语义。

### 2.3 `MCPTool` 与 `load_mcp_tools`（`mcp/tools.py`）

```python
class MCPTool:
    def __init__(
        self,
        client: Client,
        remote_tool: RemoteTool,
        *,
        name: str | None = None,
        policies: Iterable[ToolPolicy] = (),
        default_policy: ToolPolicy | None = None,
        operation_resolver: OperationResolver | None = None,
    ) -> None: ...

    @property
    def definition(self) -> LLMToolDefinition: ...

    remote_name: str
    policies: list[ToolPolicy]
    default_policy: ToolPolicy | None
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...
    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...


async def load_mcp_tools(
    client: Client,
    *,
    prefix: str = "",
    policies: Iterable[ToolPolicy] = (),
    default_policy: ToolPolicy | None = None,
) -> list[MCPTool]: ...
```

- `MCPTool` 构造时对 `policies` 做一次 `list(policies)` 拷贝，保证每个 `MCPTool` 拥有独立的 `policies` 列表（共享函数对象），同时持有独立的 `default_policy` 与 `operation_resolver` 可变属性。
- `load_mcp_tools` 将 `policies` 与 `default_policy` 透传给每个生成的 `MCPTool`；后续修改其中一个工具的 `policies` 列表（如 `.append(...)`）不得影响同批加载的其他工具。
- 不改变 MCP 借用 Client、Schema 校验、结果映射、懒加载或可选 `mcp` extra 契约。

## 3. 范围限制

- 仅修改 `tools/base.py`、`tools/function.py`、`tools/policy.py`、`mcp/tools.py` 及对应测试/示例中的自定义 `Tool` 实现（补充 `default_policy: ToolPolicy | None = None` 属性）。
- 不修改 `ToolSet`、`Models`、`Providers`、`FileTools`、`CommandTools`、`Skills` 或 `autoagent-core`。
- 不引入声明式规则引擎、权限管理器、内置 `OperationResolver` 或全局审批模式。

## 4. 验收证据

1. `FunctionTool` 构造及运行期动态设置/清空 `default_policy`；`tool.policies` 命中时 `tool.default_policy` 不参与竞争；`tool.policies` 为空或全返回 `None` 时自动触发 `tool.default_policy`（支持同步与异步）。
2. `evaluate_tool_policy` 的覆盖优先级：显式参数 `default_policy` 覆盖 `tool.default_policy`；两者均为 `None` 且 `policies` 为空时仍跳过 `parse_arguments` 和 `operation_resolver`；`tool.default_policy` 返回 `None` 时抛 `ValueError`；异常与取消正常传播。
3. `MCPTool` 独立构造及 `load_mcp_tools(..., policies=..., default_policy=...)` 批量绑定：验证各工具列表独立性、默认 `ask`/`deny` 兜底生效，以及运行期单独修改某个 MCP 工具策略仅影响该工具。
4. 全部已有 `tools`、`mcp`、`builtins`、`skills` 测试与三平台 CI 保持通过；迁移测试中手工实现的自定义 `Tool` 类满足扩展后的 `Tool` Protocol。

## 5. 验证与交付

遵循根及包级 `AGENTS.md`（按 `AD-013`/`AD-015` 独立包验证与全仓回归）：

```bash
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run ruff check .
uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests
```

在 `packages/autoagent-agent/docs/reports/REPORT-TOOL-DEFAULT-POLICY.md` 记录变更与测试证据。Coding Agent 不修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/`、`reviews/` 或 `AGENTS.md`。提交 `agent-rebuild`。
