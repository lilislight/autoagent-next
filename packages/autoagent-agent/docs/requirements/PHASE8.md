# AutoAgent Agent — Phase 8 Agent Orchestration

> 状态：负责人已确认设计（2026-12-23），待前置依赖就绪后实现与验收。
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
  models.py       # AgentDeps、OutputContract、OutputValidationError、StopCheckContext/Decision/Checker、ToolApprovalRequest/Response、AgentState、AgentOutput、Context 辅助函数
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


class AgentState(Model):
    """Internal per-turn loop state persisted in Invocation.context[state_key]."""

    step: int = 0
    max_steps: int = 20
    output_repairs: int = 0
    last_usage: LLMUsage | None = None
    token_anchor: TokenAnchor | None = None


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

### 节点 2：`prepare_request`（循环头 Header，async Operator）
- **逻辑**：
  1. 通过 `RuntimeAPI.current().bindings.get(deps_key, defaults)` 解析本轮有效 `AgentDeps`；
  2. **消费 Mailbox（唯一消费点）**：若 `deps.mailbox is not None`，调用 `drained = await deps.mailbox.drain()`，用 `format_mailbox_message` 转为 `list[LLMItem]` 并拼入本轮候选工作历史；
  3. **准备基础指令与工具声明**：将 `deps.instructions` 与 `render_skill_catalog(deps.skills)`（若 `deps.skills` 非空）合并为基础指令；从 `deps.tools.definitions` 获取当前工具定义（`deps.tools is None` 时为空列表）；计算 `output_schema`（`deps.output_contract` 存在且 `send_schema=True` 时）；
  4. **执行 `ContextInjector`**：按顺序调用 `run_context_injectors(deps.context_injectors, InjectionContext(history=working_history, step=state.step, context=context))`，收集本轮临时 `instructions` 与 `items`（**绝不写入长期工作历史**）；
  5. **按需执行 `ContextCompactor`**：若 `deps.compactor is not None`，计算请求前缀 `fingerprint` 与 `overhead_tokens`（覆盖指令 + 工具 Schema + 临时注入项），调用 `await deps.compactor.compact(...)`；若 `compacted=True`，以返回的新工作历史替换 `working_history`；
  6. **组装冻结 `LLMRequest`**：`input = [*working_history, *injected.items]`，`instructions = combined_instructions`，`tools = tool_definitions`，`output_schema = schema`，`provider_options = dict(deps.provider_options)`；同时将本轮有效 `deps.max_steps` 随节点输出传递。
- **`OutputBinding`**：
  - 若本轮发生了 Mailbox 追加或压缩替换，原子更新 `context[history_key] = working_history`（压缩命中时同步清空 `token_anchor`）；
  - 更新 `state.max_steps = deps.max_steps`（供后续同步 Edge `Condition` 读取）。

### 节点 3：`llm_call`（模型调用节点，async / Stream Operator）
- **独立成节点的意义**：配置 `llm_retry` / `llm_timeout` 后，网络/5xx 重试只会重发 `prepare_request` 已冻结的 `LLMRequest`，**绝不重复执行 Mailbox `drain()` 或 `ContextCompactor` 摘要调用**。
- **执行**：
  - `streaming=True` 时使用 `Stream(reducer)` 消费 `deps.provider.astream(request)`，`StreamReducer` 收到 `LLMStreamCompleted` 产出权威 `LLMResponse`；
  - `streaming=False` 时直接 `await deps.provider.ainvoke(request)`。
- **`OutputBinding`**：
  - 原子追加 `context[history_key] = [*old_history, *response.output]`；
  - 更新 `state.step += 1`；若 `response.usage` 非空，更新 `state.last_usage = response.usage`；若 `response.usage.input_tokens` 非空，更新 `state.token_anchor = TokenAnchor(fingerprint=prepared.fingerprint, input_tokens=response.usage.input_tokens, item_count=len(old_history))`。
- **同步出边路由（严格不回查历史）**：
  - 边 `llm_to_tools`：`bool(ctx.output.tool_calls) and ctx.context[state_key].step < ctx.context[state_key].max_steps` → `tools_execute`；
  - 边 `llm_to_evaluate`：与 `llm_to_tools` 严格互斥 → `evaluate_completion`。

### 节点 4：`tools_execute`（`Map(max_concurrency=tool_max_concurrency)` + `Suspension/Continuation`）
- **`InputMapping`**：返回上游 `LLMResponse.tool_calls`（`list[LLMToolCall]`）。
- **单 Unit Entry 逻辑**：
  1. 解析 `deps = RuntimeAPI.current().bindings.get(deps_key, defaults)`；
  2. 动态查找 `tool = deps.tools.get(call.name) if deps.tools is not None else None`；未找到返回 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=f"Unknown tool: {call.name}")], is_error=True)`；
  3. 权限求值：调用 `decision = await evaluate_tool_policy(tool, call, context=deps.tool_policy_context)`（自动应用 `tool.policies` 与 `tool.default_policy`）；
     - 若参数解析失败抛出异常，由工具自身契约或 `ainvoke` 转为 `is_error=True` 错误结果（不让非法模型参数直接炸掉整条 Workflow）；Policy / Resolver 自身意外异常按 Phase 3.3 契约传播；
  4. 按决策分支：
     - `"deny"` → 返回 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=decision.reason or "Tool execution denied by policy.")], is_error=True)`；
     - `"allow"` → 直接 `return await tool.ainvoke(call)`；
     - `"ask"` → 返回 `RuntimeAPI.current().suspend(request=ToolApprovalRequest(call=call, decision=decision), output=call, continuation="after_approval")`；
- **命名 Continuation `after_approval(call: LLMToolCall, response: ToolApprovalResponse) -> LLMToolResult`**：
  - 接受 `ToolApprovalResponse`（兼容合法 dict 经 Pydantic 校验）；
  - 若 `not approval.approved` → 返回 `LLMToolResult(call_id=call.call_id, name=call.name, content=[TextContent(text=approval.reason or "Tool execution rejected by user.")], is_error=True)`；
  - 若 `approval.approved` → 重新从当前 `deps.tools.get(call.name)` 查找工具（防止审批期间工具已被移除），若已移除返回错误结果，否则执行 `await tool.ainvoke(call)`。
- **`OutputBinding`**：
  - `Map` 按原始 `tool_calls` 顺序聚合成 `list[LLMToolResult]` 后，一次性原子追加 `context[history_key] = [*old_history, *results]`，保证工作历史中 `tool_call` 与 `tool_result` 始终成对闭合。

### 节点 5：`evaluate_completion`（唯一循环闸门，async Operator）
- **`InputMapping`**：接收互斥入边 `llm_to_evaluate`（`from_tools=False`）或 `tools_to_evaluate`（`from_tools=True`），并附带当前 `history`、最新 `LLMResponse` 与 `AgentState`。
- **精确判定顺序**：
  1. **硬步数上限**：若 `state.step >= deps.max_steps` → 返回 `stop(stop_reason="max_steps", parsed=None)`，正常路由至 `finish`（即使配置了 `OutputContract`，达步数上限时亦允许正常走到 `finish` 返回 `AgentOutput(parsed=None, stop_reason="max_steps")`，由上层按 `stop_reason` 处理）。
  2. **工具执行返回（`from_tools=True`）**：
     - 若配置了 `deps.stop_checker`，调用之（`from_tools=True, parsed=None`）；若返回 `allow_stop=True`，返回 `stop(stop_reason="stop_checker")`；若返回 `allow_stop=False` 且带 `feedback`，通过 `OutputBinding` 追加反馈后 `continue`；
     - 未配置 `deps.stop_checker` 时，直接 `continue` 回到 `prepare_request` 让模型查看工具结果。
  3. **无工具调用返回（`from_tools=False`）**：
     - **① 窥视 Mailbox（非消费）**：若 `deps.mailbox is not None` 且 `await deps.mailbox.has_pending()` 为 `True` → 直接 `continue` 回 `prepare_request`（跳过本轮结构化输出校验与 `stop_checker`，先处理新到达的 Steering/Agent 消息）；
     - **② 结构化输出 `OutputContract` 校验与自动修复**：
       - 若配置了 `deps.output_contract`：调用 `response.parse(contract.target_type)`；
       - 校验失败（捕获 `ValidationError`）：
         - 若 `state.output_repairs < contract.max_repair_attempts` 且 `state.step < deps.max_steps`：提取紧凑字段错误列表（`loc: msg`，不含 Python traceback）构造修复提示 `LLMMessage(role="user", content=[TextContent(text=...)])`，标记 `output_repairs += 1` 经 `OutputBinding` 追加到 `history`，返回 `continue` 回 `prepare_request`；
         - 若修复次数耗尽（`state.output_repairs >= contract.max_repair_attempts`）：抛出 `OutputValidationError(message, raw_text=response.text, attempts=state.output_repairs + 1)`，使 Invocation 明确失败并由 Core 记录到 `result.errors`。
     - **③ 自定义 `stop_checker`**：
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
2. **并行工具、权限与挂起恢复**：同一轮同时触发 `allow`、`deny`、`ask` 三个工具；`allow` 即时完成并产出 `call_output` 事件，`ask` 挂起；在 `suspended` 边界执行 `checkpoint()` → `unload()` → `Invocation.from_checkpoint(..., bindings={"agent": deps})` → `resume({sid: ToolApprovalResponse(approved=True)})` 完整恢复且不重跑已完成的 `allow` 工具；覆盖用户拒绝审批及审批期间移除工具的错误降级；覆盖运行期修改 `Tool.policies`/`Tool.default_policy` 与 `deps.tool_policy_context` 立即生效。
3. **Steering 与硬打断恢复**：
   - 软插话：在 `llm_call` 或工具执行期间向 `InMemoryMailbox` 投递消息，验证 `evaluate_completion` 窥视不提前结束、`prepare_request` 唯一消费并写入历史；
   - 硬打断：在工具执行/审批挂起中途 `await inv.cancel()`，拿到 `result.context["history"]`（尾部含未闭合 `LLMToolCall`），启动下一轮新 `Invocation` 验证 `start` 自动补齐合成 `LLMToolResult` 且后续模型调用协议合法。
4. **上下文注入与压缩闭环**：验证 `ContextInjector` 注入内容仅出现于 `LLMRequest` 而不污染 `result.context["history"]`；验证长工具轮次触发 `DefaultContextCompactor`（Level 1 裁剪与 Level 2 摘要），压缩后直接替换 `context["history"]` 并清零旧 `token_anchor`；验证 `llm_call` 配置 `RetryPolicy` 重试时不重跑 `prepare_request` 的压缩或 Mailbox 消费。
5. **结构化输出与自定义完成检查**：
   - `OutputContract` 校验通过返回强类型 `AgentOutput.parsed`；
   - 首次输出非法 JSON / 字段缺失时自动追加紧凑错误反馈并回环修复成功；
   - 连续超过 `max_repair_attempts` 抛出 `OutputValidationError` 令 Invocation `failed`；
   - 触及 `max_steps` 时（无论是否配置 `OutputContract`）正常走到 `finish` 返回 `AgentOutput(parsed=None, stop_reason="max_steps")`；
   - 自定义 `stop_checker`（如模拟未完成 Todos）打回并注入反馈，再次完成后正常结束。
6. **组合与复用**：同一已编译 `WorkflowIR` 并发驱动多个不同 `AgentDeps` 的 `Invocation` 互不串扰；作为 `SubWorkflow` 嵌入父业务流（含两个不同 `deps_key` 的 Agent 共享 `history_key` 接力执行），审批挂起与流式事件穿透至外层 `Invocation`。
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
