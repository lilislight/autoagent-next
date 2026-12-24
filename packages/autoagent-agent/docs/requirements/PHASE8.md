# AutoAgent Agent — Phase 8 Agent Orchestration

> 状态：负责人已确认设计及实施前审查对齐（2026-12-23，覆盖 F3、F6、F7、F8、F9、F10），待前置依赖就绪后实现与验收。
> 分支：`agent-rebuild`；前置依赖：
> 1. `autoagent-core` 的 `RUNTIME-BINDINGS` 已验收并经 `main` 同步至 `agent-rebuild`；
> 2. `autoagent-agent` 的 `TOOL-DEFAULT-POLICY` 与 `PHASE7` 已验收。
> 依据：`DESIGN.md` §11–12、`AD-013`/`AD-018`/`AD-020`/`AD-022`–`AD-025`，根及包 `AGENTS.md`。

## 1. 目标与边界

基于 `autoagent-core` 原生编排原语（`Workflow`、`Node`、`Edge`、`Operator`、`Map`、`Stream`、`Suspension/Continuation`、`ContextPatch`、`UserEvents`、`Runtime Bindings`），将 Phase 1–7 组件（`models`、`providers`、`tools`、`skills`、`context`）组合成简洁、高性能、可复用的 6 节点标准 Agent Workflow（`autoagent.agent.orchestration`）。

**核心架构原则**：

- **状态与依赖彻底分离（`AD-023`）**：
  - Turn 内实时工作历史（`list[LLMItem]`）与轮次状态存放在 `Invocation.context`（纯原生/Pydantic 数据，随 `InvocationResult.context` 默认公开，随 `checkpoint()` 原子保存）；
  - 不可序列化的运行期外部依赖集中封装在强类型 `AgentDeps`，通过 Core 通用 `Invocation(..., bindings={deps_key: deps})` 注入，不污染 `Context` 或 `Checkpoint`。
- **单份 `WorkflowIR` 跨会话复用**：`build_agent_workflow()` 产出的静态图可编译一次供任意数量并发 `Invocation` 共享，亦可直接作为 `SubWorkflow` 嵌入更大的自定义业务工作流。
- **宿主职责明确分离（`DESIGN.md §2.3`）**：本包不实现宿主 Session 管理器、`session.run()` 包装、单会话并发防重入锁、数据库持久化或跨进程队列；仅提供轻量的 `Invocation.context` 读写辅助函数供外部/Host 组合。

## 2. 模块组织与公开接口

推荐目录结构：

```text
packages/autoagent-agent/src/autoagent/agent/orchestration/
  __init__.py
  models.py       # AgentDeps、OutputContract、OutputValidationError、StopCheckContext/Decision/Checker、ToolApprovalRequest/Response、PendingToolApproval、AgentState、AgentOutput、Context 辅助函数
  events.py       # 节点 UserEvents 映射器与事件类型约定
  workflow.py     # build_agent_workflow 及 6 个核心 Operator / Hook
```

### 2.1 核心配置与数据契约（`models.py`）

```python
@dataclass
class OutputContract:
    """Structured output validation and automatic repair contract."""

    target_type: Any
    schema: dict[str, JsonValue] | None = None    # None 时构造期通过 TypeAdapter(target_type).json_schema() 生成一次
    send_schema: bool = True                      # 是否传入 LLMRequest.output_schema
    max_repair_attempts: int = 3                  # 校验失败后自动打回修复的最大次数（>= 0）


class OutputValidationError(ValueError):
    """Raised when structured output validation fails after exhausting repair attempts."""

    def __init__(
        self,
        message: str,
        *,
        raw_text: str,
        attempts: int,
    ) -> None: ...


@dataclass
class StopCheckContext:
    """Read-only context passed to custom completion checkers."""

    response: LLMResponse
    parsed: Any                                   # OutputContract 校验通过后的强类型对象，否则为 None
    history: Sequence[LLMItem]
    step: int
    context: Mapping[str, Any]
    from_tools: bool                              # True 表示刚执行完 tools_execute；False 表示 llm_call 无工具调用


@dataclass
class StopDecision:
    allow_stop: bool
    feedback: str | list[LLMItem] | None = None   # allow_stop=False 时追加至工作历史的反馈


StopChecker = Callable[
    [StopCheckContext],
    StopDecision | Awaitable[StopDecision],
]


@dataclass
class AgentDeps:
    """Mutable runtime capabilities injected via Core Runtime Bindings."""

    # 1. 模型调用
    provider: LLMProvider
    model: str
    instructions: str | None = None
    provider_options: dict[str, JsonValue] = field(default_factory=dict)

    # 2. 工具与技能（所有 ToolPolicy / default_policy 均直接挂在 Tool 上）
    tools: ToolSet | None = None
    skills: Sequence[Skill] = ()
    tool_policy_context: Mapping[str, Any] = field(default_factory=dict)

    # 3. 实时信箱与上下文工程
    mailbox: Mailbox | None = None
    context_injectors: Sequence[ContextInjector] = ()
    compactor: ContextCompactor | None = None

    # 4. 循环控制、结构化输出与完成检查
    max_steps: int = 20
    output_contract: OutputContract | None = None
    stop_checker: StopChecker | None = None


class ToolApprovalRequest(Model):
    """Suspension request payload emitted when a tool policy returns 'ask'."""

    call: LLMToolCall
    decision: ToolDecision


class ToolApprovalResponse(Model):
    """External response payload used to resume a suspended tool approval."""

    approved: bool
    reason: str | None = None


class PendingToolApproval(Model):
    """Serializable Segment output binding an approval wait to its advertised tool definition."""

    call: LLMToolCall
    definition_hash: str


class AgentState(Model):
    """Internal per-turn loop state persisted in Invocation.context[state_key]."""

    step: int = 0
    max_steps: int = 20
    output_repairs: int = 0
    last_usage: LLMUsage | None = None
    token_anchor: TokenAnchor | None = None
    pending_response: LLMResponse | None = None


class AgentOutput(Model):
    """Final structured output produced by the 'finish' exit node."""

    response: LLMResponse
    text: str
    parsed: Any = None
    steps: int
    stop_reason: Literal["completed", "max_steps", "stop_checker"]
```

- **Context 读写辅助函数**（纯函数，无状态、无锁、不执行 `Invocation.run()`）：
  - `agent_initial_context(*, history: Sequence[LLMItem] = (), last_usage: LLMUsage | None = None, token_anchor: TokenAnchor | None = None, history_key: str = "history", state_key: str = "agent_state", extra: Mapping[str, Any] | None = None) -> dict[str, Any]`
  - `extract_agent_history(context: Mapping[str, Any], *, history_key: str = "history", state_key: str = "agent_state") -> tuple[list[LLMItem], LLMUsage | None]`
- 外部/Host 只需：Turn 开始从存储加载 `history` 经 `agent_initial_context(...)` 传入 `Invocation` → 执行 `run()` / `resume()` → 在稳定边界或终态调用 `extract_agent_history(result.context)` 回写存储。

### 2.2 Workflow Builder 签名（`workflow.py`）

```python
def build_agent_workflow(
    *,
    workflow_id: str = "agent",
    version: str = "1",
    deps_key: str = "agent",
    history_key: str = "history",
    state_key: str = "agent_state",
    defaults: AgentDeps | None = None,
    streaming: bool = True,
    tool_max_concurrency: int = 8,
    llm_retry: RetryPolicy | None = None,
    llm_timeout: TimeoutPolicy | None = None,
    tool_timeout: TimeoutPolicy | None = None,
    user_events: bool = False,
) -> Workflow: ...
```

- `deps_key`、`history_key`、`state_key` 可配置，确保多个 Agent 作为 `SubWorkflow` 嵌入同一父工作流时既可按需隔离状态，也可通过共享 `history_key` 接力共享历史。
- `defaults` 允许快速本地脚本在不传 `bindings` 时也能直接 `Invocation(workflow, input="...")` 运行；传入 `bindings={deps_key: deps}` 时优先使用绑定对象；两者均缺失时在 Operator 执行期抛出明确 `RuntimeError`（快速失败）。

## 3. 6 节点单回边拓扑与逐节点契约

```text
start
  │
  ▼
prepare_request  ◀────────────────────────────────────────────────────┐
  │                                                                   │
  ▼                                                                   │
llm_call                                                              │
  ├──[有 tool_calls 且 step < max_steps]──▶ tools_execute             │
  │                                            │                      │
  │                                            ▼                      │
  └──[无 tool_calls 或 step >= max_steps]──▶ evaluate_completion ─────┘
                                               │      [continue: 唯一 Back Edge]
                                               ▼ [stop]
                                             finish
```

拓扑性质：全图仅包含**唯一一个自然循环区域** `{prepare_request, llm_call, tools_execute, evaluate_completion}` 与**唯一一条 Back Edge**（`evaluate_completion -> prepare_request`），严格符合 `autoagent-core` 可约循环编译契约，无 `LOOP_REGION_OVERLAP` 或多余占位节点。

### 节点 1：`start`（入口）
- **输入**：接受 `str`、`list[LLMContent]`、`list[LLMItem]` 或 `None`（空输入，用于纯继续已有历史或纯 Mailbox 唤醒）。
- **逻辑**：
  1. 读取 `context.get(history_key, ())`，调用 Phase 7 `repair_dangling_tool_calls(...)` 自动补齐上次硬打断/异常遗留的未闭合 `LLMToolCall`；
  2. 将新输入规范化为 `list[LLMItem]`（`str` 转为单条 `LLMMessage(role="user", content=[TextContent(text=...)])`；`list[LLMContent]` 转为单条 `LLMMessage(role="user", content=...)`；`list[LLMItem]` 原样使用）；
  3. 产出本轮新增与修复结果。
- **`OutputBinding`**：
  - 原子提交 `history_key: [*repaired_history, *new_items]`；
  - 初始化本轮 `state_key: AgentState(step=0, max_steps=..., output_repairs=0, last_usage=prev_state.last_usage, token_anchor=prev_state.token_anchor)`（保留跨 Turn 传入的 `last_usage` / `token_anchor` 以便首轮即命中锚点估算；若发生了悬挂修复，清空 `token_anchor`）。

### 节点 2：`prepare_request`（循环头 Header，async Operator，已对齐 F3、F6）
- **逻辑（严格按序消除 Mailbox 丢失窗口，F6）**：
  1. 通过 `RuntimeAPI.current().bindings.get(deps_key, defaults)` 解析本轮有效 `AgentDeps`；
  2. **非破坏性窥视 Mailbox**：若 `deps.mailbox is not None`，先调用 `peeked = await deps.mailbox.peek()`，用 `format_mailbox_message` 转为 `peeked_items: list[LLMItem]`，并拼接候选历史 `candidate_history = [*current_history, *peeked_items]`（此时尚未从 Mailbox 删除任何消息）；
  3. **准备基础指令与工具声明**：将 `deps.instructions` 与 `render_skill_catalog(deps.skills)`（若 `deps.skills` 非空）合并为基础指令；从 `deps.tools.definitions` 获取当前工具定义（`deps.tools is None` 时为空列表）；计算 `output_schema`（`deps.output_contract` 存在且 `send_schema=True` 时）；仅基于稳定前缀计算 `request_fingerprint` 与 `fixed_overhead_tokens`；
  4. **执行 `ContextInjector`**：按顺序调用 `run_context_injectors(deps.context_injectors, InjectionContext(history=candidate_history, step=state.step, context=context))`，收集本轮临时 `instructions` 与 `items`（**绝不写入长期工作历史**），并估算本轮 `ephemeral_tokens`；
  5. **按需执行 `ContextCompactor`**：若 `deps.compactor is not None`，调用 `await deps.compactor.compact(CompactionContext(history=candidate_history, model=deps.model, provider=deps.provider, token_anchor=state.token_anchor, request_fingerprint=request_fingerprint, fixed_overhead_tokens=fixed_overhead_tokens, ephemeral_tokens=ephemeral_tokens, protected_tail_items=len(peeked_items), max_output_tokens=...))`；若 `compacted=True`，以返回的新工作历史替换 `candidate_history`；
     - **故障安全边界**：第 4、5 步中若任意 `ContextInjector` 或 `ContextCompactor`（含摘要 LLM 调用）发生异常、超时或任务取消，`Mailbox` 尚未被消费，消息零丢失；
  6. **组装冻结 `LLMRequest`**：`input = [*candidate_history, *injected.items]`，`instructions = combined_instructions`，`tools = tool_definitions`，`output_schema = schema`，`provider_options = dict(deps.provider_options)`；随输出携带 `request_fingerprint`、`ephemeral_tokens`、`max_steps=deps.max_steps` 及本轮历史变更信息；
  7. **最终消费 Mailbox**：仅在上述全部准备与组装成功后，若 `peeked` 非空，在返回前最后一步调用 `await deps.mailbox.drain(limit=len(peeked))` 精确消费刚才 `peek` 到的队头消息（期间并发新到达队尾的消息留待下一轮），随后无任何额外 `await`，立即交由 Core 同步 `OutputBinding` 原子写入 `context[history_key]`。
     - **交付保证说明**：该顺序消除了注入/压缩/超时/取消导致的消息丢失窗口；对于极端外部存储 `drain()` 返回瞬间进程被硬杀的场景，沿用 Core 对外部副作用非事务性的既定契约，不宣称跨系统 exactly-once。
- **`OutputBinding`**：
  - 若本轮消费了 Mailbox 消息或发生了压缩替换，原子更新 `context[history_key] = candidate_history`（压缩命中时同步清空 `token_anchor`）；
  - 更新 `state.max_steps = deps.max_steps`（供后续同步 Edge `Condition` 读取）。

### 节点 3：`llm_call`（模型调用节点，async / Stream Operator，已对齐 F3）
- **独立成节点的意义**：配置 `llm_retry` / `llm_timeout` 后，网络/5xx 重试只会重发 `prepare_request` 已冻结的 `LLMRequest`，**绝不重复执行 Mailbox `drain()` 或 `ContextCompactor` 摘要调用**。
- **执行**：
  - `streaming=True` 时使用 `Stream(reducer)` 消费 `deps.provider.astream(request)`，`StreamReducer` 收到 `LLMStreamCompleted` 产出权威 `LLMResponse`；
  - `streaming=False` 时直接 `await deps.provider.ainvoke(request)`。
- **`OutputBinding`**：
  - 原子追加 `context[history_key] = [*old_history, *response.output]`；
  - 更新 `state.step += 1`；若 `response.usage` 非空，更新 `state.last_usage = response.usage`；若 `response.usage.input_tokens` 非空，更新 `state.token_anchor = TokenAnchor(fingerprint=prepared.fingerprint, input_tokens=response.usage.input_tokens, item_count=len(old_history), ephemeral_tokens=prepared.ephemeral_tokens)`。
- **同步出边路由（严格不回查历史）**：
  - 边 `llm_to_tools`：`bool(ctx.output.tool_calls) and ctx.context[state_key].step < ctx.context[state_key].max_steps` → `tools_execute`；
  - 边 `llm_to_evaluate`：与 `llm_to_tools` 严格互斥 → `evaluate_completion`。

### 节点 4：`tools_execute`（`Map(max_concurrency=tool_max_concurrency)` + `Suspension/Continuation`，已对齐 F7、F8）
- **`InputMapping`**：返回上游 `LLMResponse.tool_calls`（`list[LLMToolCall]`）。
- **单 Unit Entry 逻辑**：
  1. 解析 `deps = RuntimeAPI.current().bindings.get(deps_key, defaults)`；
  2. 动态查找 `tool = deps.tools.get(call.name) if deps.tools is not None else None`；未找到返回 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=f"Unknown tool: {call.name}")], is_error=True)`；
  3. **参数解析与权限求值严格分离（F8）**：
     - 读取 `effective_default = getattr(tool, "default_policy", None)`；
     - 若 `not tool.policies and effective_default is None`（无任何权限配置）：跳过权限阶段，直接 `return await tool.ainvoke(call)`（由工具自身契约处理非法参数并返回错误 `LLMToolResult`）；
     - 否则，先独立调用 `args = tool.parse_arguments(call)`：
       - 若此处抛出普通 `Exception`（不捕获 `BaseException`/`CancelledError`），直接构造可读的 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=f"Invalid tool arguments: {exc}")], is_error=True)` 返回，**不执行工具**；
       - 解析成功后调用 `decision = await evaluate_tool_policy(tool, call, context=deps.tool_policy_context, parsed_args=args)`；此调用抛出的任何异常 100% 来自 `operation_resolver` / `ToolPolicy` / `default_policy`，**原样向上传播**，绝不吞掉为工具错误结果。
  4. 按决策分支：
     - `"deny"` → 返回 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=decision.reason or "Tool execution denied by policy.")], is_error=True)`；
     - `"allow"` → 直接 `return await tool.ainvoke(call)`；
     - `"ask"` → 计算 `definition_hash = tool_definition_hash(tool.definition)`（`tool.definition` 规范化 JSON 的 SHA-256 十六进制摘要），返回：
       ```python
       RuntimeAPI.current().suspend(
           request=ToolApprovalRequest(call=call, decision=decision),
           output=PendingToolApproval(call=call, definition_hash=definition_hash),
           continuation="after_approval",
       )
       ```
- **命名 Continuation `after_approval(pending: PendingToolApproval, response: ToolApprovalResponse) -> LLMToolResult`（已对齐 F7）**：
  - 接受 `ToolApprovalResponse`（兼容合法 dict 经 Pydantic 校验）；
  - 若 `not approval.approved` → 返回 `LLMToolResult(call_id=pending.call.call_id, name=pending.call.name, content=[TextContent(text=approval.reason or "Tool execution rejected by user.")], is_error=True)`；
  - 若 `approval.approved` → 执行三项恢复校验（完全可序列化，兼容跨进程 Checkpoint/Load）：
    1. 重新查找 `current_tool = deps.tools.get(pending.call.name) if deps.tools is not None else None`；缺失则返回错误 `LLMToolResult`（工具已移除）；
    2. **定义指纹校验**：校验 `tool_definition_hash(current_tool.definition) == pending.definition_hash`；不一致说明审批期间同名工具已被替换为不同定义的工具，旧授权自动失效，返回错误 `LLMToolResult`（例如 `"Tool definition changed after approval; authorization invalidated."`）；
    3. **当前策略重检防 `deny`**：若当前工具配置了 `policies` 或 `default_policy`，按 F8 同样方式先解析参数再重算 `decision = await evaluate_tool_policy(current_tool, pending.call, context=deps.tool_policy_context, parsed_args=args)`；若当前策略变为 `"deny"`，禁止执行并返回拒绝 `LLMToolResult`（旧审批绝不覆盖当前 `"deny"`）；若仍为 `"allow"` 或 `"ask"`，执行 `return await current_tool.ainvoke(pending.call)`。
  - 边界说明：无定义变更的底层同 Schema 实现替换由调用方/Host 通过 `ToolPolicy` 或版本化 `tool_policy_context` 管控，SDK 不依赖不可序列化的 Python 对象 `id`。
- **`OutputBinding`**：
  - `Map` 按原始 `tool_calls` 顺序聚合成 `list[LLMToolResult]` 后，一次性原子追加 `context[history_key] = [*old_history, *results]`，保证工作历史中 `tool_call` 与 `tool_result` 始终成对闭合。

### 节点 5：`evaluate_completion`（唯一循环闸门，async Operator，已对齐 F9、F10）
- **`InputMapping`**：接收互斥入边 `llm_to_evaluate`（`from_tools=False`）或 `tools_to_evaluate`（`from_tools=True`），并附带当前 `history`、最新 `LLMResponse` 与 `AgentState`。
- **统一精确判定顺序（两条入边共享同一全局优先级）**：
  1. **① 硬步数上限（最高优先级，含 F9 历史闭合）**：
     - 若 `state.step >= deps.max_steps`：
       - 若 `from_tools is False` 且 `response.tool_calls` 非空：按顺序为这些未执行的 `LLMToolCall` 生成合成错误结果 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text="[Not executed: maximum step limit reached]")], is_error=True)`，交由 `OutputBinding` 原子追加到 `context[history_key]`，确保正常结束产出的历史 100% 通过 `validate_tool_history()`（与硬取消留下的 `"[Interrupted: tool execution did not complete]"` 区分清晰）；
       - 返回 `stop(stop_reason="max_steps", parsed=None)`，正常路由至 `finish`（即使配置了 `OutputContract`，达步数上限时亦允许正常走到 `finish` 返回 `AgentOutput(parsed=None, stop_reason="max_steps")`，由上层按 `stop_reason` 决策）。
  2. **② 统一 Mailbox 窥视（两条分支均先检查，F10）**：
     - 若 `deps.mailbox is not None` 且 `await deps.mailbox.has_pending()` 为 `True` → 直接 `continue` 回 `prepare_request`（无论来自 `tools_execute` 还是 `llm_call`，均不允许 `stop_checker` 或 `OutputContract` 绕过待处理的 Steering/Agent 消息）。
  3. **③ 工具执行返回分支（`from_tools=True`）**：
     - 若配置了 `deps.stop_checker`，调用之（`from_tools=True, parsed=None`）；若返回 `allow_stop=True`，返回 `stop(stop_reason="stop_checker")`；若返回 `allow_stop=False` 且带 `feedback`，通过 `OutputBinding` 追加反馈后 `continue`；
     - 未配置 `deps.stop_checker` 时，直接 `continue` 回到 `prepare_request` 让模型查看工具结果。
  4. **④ 无工具调用返回分支（`from_tools=False`）**：
     - **结构化输出 `OutputContract` 校验与自动修复**：
       - 若配置了 `deps.output_contract`：调用 `response.parse(contract.target_type)`；
       - 校验失败（捕获 `ValidationError`）：
         - 若 `state.output_repairs < contract.max_repair_attempts` 且 `state.step < deps.max_steps`：提取紧凑字段错误列表（`loc: msg`，不含 Python traceback）构造修复提示 `LLMMessage(role="user", content=[TextContent(text=...)])`，标记 `output_repairs += 1` 经 `OutputBinding` 追加到 `history`，返回 `continue` 回 `prepare_request`；
         - 若修复次数耗尽（`state.output_repairs >= contract.max_repair_attempts`）：抛出 `OutputValidationError(message, raw_text=response.text, attempts=state.output_repairs + 1)`，使 Invocation 明确失败并由 Core 记录到 `result.errors`。
     - **自定义 `stop_checker`**：
       - 若配置了 `deps.stop_checker`：调用之（传入 `StopCheckContext(response, parsed, history, step, context, from_tools=False)`）；
       - 返回 `allow_stop=False`：若 `feedback` 非空，经 `OutputBinding` 追加为 `LLMMessage(role="user", ...)`（或给定 `list[LLMItem]`）到 `history`，返回 `continue` 回 `prepare_request`；
       - 返回 `allow_stop=True`（或未配置 `stop_checker`）：返回 `stop(stop_reason="completed", parsed=parsed)` 路由至 `finish`。
- **同步出边路由**：
  - `evaluate_continue`：`not ctx.output.should_stop` → `prepare_request`（唯一 Back Edge）；
  - `evaluate_finish`：`ctx.output.should_stop` → `finish`。

### 节点 6：`finish`（结构出口）
- 输出 `AgentOutput(response=..., text=response.text, parsed=..., steps=state.step, stop_reason=...)`，作为 `InvocationResult.outputs["finish"]`。

## 4. `UserEvents` 呈现事件（`user_events=True` 时启用）

复用 Core `Node.user_events` 六阶段同步 Mapper，直接交付原生业务数据（不假设持久化或队列）：

| 节点 | Core 阶段 | `UserEventSpec.type` | `data` 语义 |
| --- | --- | --- | --- |
| `start` | `node_output` | `agent.input` | 本轮规范化的用户输入 `list[LLMItem]` |
| `prepare_request` | `node_output` | `agent.mailbox` / `agent.compaction` | 若本轮消费了 Mailbox 消息或发生了压缩，发出对应摘要数据（无变化返回 `None` 跳过；若两者同时发生可用明确结构或分项表达） |
| `llm_call` | `chunk` | `agent.response.delta` | 透传 `LLMStreamDelta` / `LLMStreamItem` |
| `llm_call` | `node_output` | `agent.response` | 权威 `LLMResponse` |
| `tools_execute` | `suspended` | `agent.approval.requested` | `{"suspension_id": ctx.suspension_id, "request": ctx.request}` |
| `tools_execute` | `responded` | `agent.approval.resolved` | `{"suspension_id": ctx.suspension_id, "response": ctx.value}` |
| `tools_execute` | `call_output` | `agent.tool.result` | 单个已完成的 `LLMToolResult`（并行审批期间已完成工具实时可见） |
| `finish` | `node_output` | `agent.completed` | 最终 `AgentOutput` |

## 5. 跨包端到端验收标准（`AD-013`）

正式跨包集成测试放入仓库根目录 `tests/`（使用真实 `autoagent-core` `WorkflowCompiler`/`Invocation` + 真实 `HTTPLLMProvider` + `MockTransport` + `ChatCompletionsAdapter`/`ResponsesAdapter` + 真实 `FunctionTool`/`ToolSet`/`DefaultContextCompactor`/`InMemoryMailbox`）：

1. **基础多轮与流式对话**：单轮、多轮（经 `agent_initial_context` / `extract_agent_history` 接续）、流式 `chunk` 与非流式模式一致；`UserEvents` 正确触发且关闭时零采集。
2. **并行工具、权限、异常边界与审批安全恢复（含 F7、F8）**：
   - 同一轮同时触发 `allow`、`deny`、`ask` 三个工具；`allow` 即时完成并产出 `call_output` 事件，`ask` 挂起；在 `suspended` 边界执行 `checkpoint()` → `unload()` → `Invocation.from_checkpoint(..., bindings={"agent": deps})` → `resume({sid: ToolApprovalResponse(approved=True)})` 完整恢复且不重跑已完成的 `allow` 工具；
   - **F7 回归**：审批挂起期间将同名工具替换为不同 Schema 定义的新工具，用户批准后恢复执行被拒绝（返回错误 `LLMToolResult` 而不执行新工具）；审批挂起期间将工具策略改为 `deny`，用户批准后仍被拒绝；覆盖用户拒绝审批及审批期间移除工具的错误降级；
   - **F8 回归**：模型输出非法 JSON / 缺参调用带 Policy 的工具时返回错误 `LLMToolResult` 并继续循环；Resolver 或 Policy 自身抛出 `ValueError` 时直接传播导致 Invocation `failed`，不被误吞为工具错误结果。
3. **Steering、消息可靠性与硬打断恢复（含 F6、F10）**：
   - **F6 回归**：在 `prepare_request` 中向 `Mailbox` 投递消息，同时让 `ContextInjector` 或 `ContextCompactor` 抛异常/失败，验证消息仍保留在 `Mailbox` 中未丢失，后续重试或新调用仍可正常消费；正常完成时 `peek + drain(limit)` 不丢失期间并发新入队消息；
   - **F10 回归**：工具执行期间向 `InMemoryMailbox` 投递消息，且配置了在 `from_tools=True` 时试图返回 `allow_stop=True` 的 `stop_checker`，验证 `evaluate_completion` 先窥视 Mailbox 并回环 `prepare_request`，不被 `stop_checker` 绕过；
   - 硬打断：在工具执行/审批挂起中途 `await inv.cancel()`，拿到 `result.context["history"]`（尾部含未闭合 `LLMToolCall`），启动下一轮新 `Invocation` 验证 `start` 自动补齐合成 `LLMToolResult`（`[Interrupted: ...]`）且后续模型调用协议合法。
4. **上下文注入与压缩闭环（含 F3）**：验证 `ContextInjector` 注入内容仅出现于 `LLMRequest` 而不污染 `result.context["history"]`；验证 `TokenAnchor` 准确记录 `ephemeral_tokens` 避免跨轮重复计费；验证长工具轮次触发 `DefaultContextCompactor`（Level 1 裁剪与 Level 2 摘要），压缩后直接替换 `context["history"]` 并清零旧 `token_anchor`；验证 `llm_call` 配置 `RetryPolicy` 重试时不重跑 `prepare_request` 的压缩或 Mailbox 消费。
5. **结构化输出、步数上限与自定义完成检查（含 F9）**：
   - `OutputContract` 校验通过返回强类型 `AgentOutput.parsed`；
   - 首次输出非法 JSON / 字段缺失时自动追加紧凑错误反馈并回环修复成功；
   - 连续超过 `max_repair_attempts` 抛出 `OutputValidationError` 令 Invocation `failed`；
   - **F9 回归**：触及 `max_steps` 时（包含模型在最后一步返回 `tool_calls` 且配置/未配置 `OutputContract` 的场景）正常走到 `finish` 返回 `AgentOutput(parsed=None, stop_reason="max_steps")`，且 `result.context["history"]` 已补齐 `[Not executed: maximum step limit reached]` 并通过 `validate_tool_history()`；
   - 自定义 `stop_checker`（如模拟未完成 Todos）打回并注入反馈，再次完成后正常结束。
6. **组合与复用**：同一已编译 `WorkflowIR` 并发驱动多个不同 `AgentDeps` 的 `Invocation` 互不串扰；作为 `SubWorkflow` 嵌入父业务流（含两个不同 `deps_key` 的 Agent 共享 `history_key` 接力执行），审批挂起与流式事件穿透至外层 `Invocation`；独立 Sub-Agent 工具内嵌套运行另一独立 `Invocation` 时双方 `bindings` 严格隔离。
7. **可运行离线示例**：新增 `packages/autoagent-agent/examples/agent_workflow.py`，无网络展示构建、流式、工具审批挂起/恢复与多轮接续。

## 6. 验证与交付

遵循根及包级 `AGENTS.md`：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests tests
uv build --package autoagent-agent
```

运行 `examples/agent_workflow.py` 并验证三平台 GitHub Actions CI。编写实现报告 `packages/autoagent-agent/docs/reports/REPORT-PHASE8-ORCHESTRATION.md`。Coding Agent 不修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/`、`reviews/` 或 `AGENTS.md`。提交 `agent-rebuild`。
