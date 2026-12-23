# AutoAgent Agent — Phase 7 Context Engineering & Mailbox

> 状态：负责人已确认设计（2026-12-23），待实现与验收。
> 分支：`agent-rebuild`；设计基线 `4d9eb910e8d0b84db3e280f67f3e4d9081c98fa7`（Phase 1–6 已验收）。
> 依据：`DESIGN.md` §11、`AD-018`/`AD-020`/`AD-024`，根及包 `AGENTS.md`。
> V2 语义参考（仅参考成熟 Prompt、锚点估算、原子单元切分与 Signal 契约，不移植旧 `ContextView`/`CommandInvoker`/`AgentRuntimeExtension`）：`AutoAgent-legacy` 中 `autoagent/agent/workflow/compaction.py`、`policy.py`、`subagents.py`、`core/commands/signals.py`。

## 1. 目标与边界

建立宿主无关、可独立测试、与 `autoagent-core` 解耦的上下文工程与实时消息信箱模块（`autoagent.agent.context`），为 Phase 8 Agent Workflow 及任意自定义 Workflow 提供四项正交能力：

1. **历史完整性与锚点工具**：原子交互单元切分、工具历史校验、硬打断后悬挂 `LLMToolCall` 自动修复，以及 `TokenAnchor` 增量估算锚点。
2. **`ContextInjector`（每轮临时上下文注入）**：在构建单次 `LLMRequest` 时按需注入动态信息（当前时间、Todos、检索结果等），只进入本次请求、绝不写回长期工作历史，保护 KV Prompt Cache 前缀。
3. **`ContextCompactor`（工作历史按需压缩）**：采用两级策略——**Level 1 零 LLM 成本旧工具输出裁剪 → Level 2 保留尾部与最新用户消息 + V2 风格分批增量 LLM 摘要**，默认触发水位 `0.80`、目标水位 `0.30`，压缩后直接替换当前工作历史（`AD-020`）。
4. **`Mailbox`（统一实时收件箱）**：承接运行中用户插话（Steering）与多 Agent 异步互发消息；提供 `Mailbox` Protocol、有界默认内存实现 `InMemoryMailbox` 及标准消息格式化函数。

**明确不在本阶段 / 属于宿主职责**：

- 不实现 Session 生命周期管理、单会话并发锁/防重入、数据库持久化存储或宿主级 FIFO 排队队列。
- 不维护双份原始历史与压缩视图（`ContextView` / `HistorySegment` / 范围替换映射 / 版本系统）；完整用户展示归档由 Phase 8 `UserEvents` 与外部持久化承担（`AD-020`）。
- 不依赖 `autoagent-core` 的未完工 `Runtime Bindings`；按 `AD-013` 在 `packages/autoagent-agent` 内独立验证，不新增第三方依赖（复用已有 Pydantic 与 Phase 1–2 `models`/`providers`）。

## 2. 模块组织

推荐目录结构（内部私有 helper 可按需拆分）：

```text
packages/autoagent-agent/src/autoagent/agent/context/
  __init__.py
  history.py      # TokenAnchor、原子单元切分、工具配对校验与悬挂修复、摘要序列化
  injector.py     # InjectionContext、InjectionResult、ContextInjector
  compactor.py    # CompactionContext、CompactionResult、ContextCompactor、DefaultContextCompactor、DEFAULT_COMPACTION_PROMPT
  mailbox.py      # MailboxLimits、MailboxMessage、Mailbox、InMemoryMailbox、format_mailbox_message
```

公开导出保持在 `autoagent.agent.context`；根 `autoagent.agent.__init__.py` 继续保持轻量。

## 3. 历史结构工具与 `TokenAnchor`（`history.py`）

### 3.1 `TokenAnchor`

```python
class TokenAnchor(Model):
    """Cached token measurement anchored to one completed LLM request prefix."""

    fingerprint: str
    input_tokens: int
    item_count: int
```

- `fingerprint` 由请求稳定前缀（如 `model`、`instructions`、`tools` 定义、`output_schema`）计算得出，具体哈希格式由实现决定并保持确定性。
- 复用 V2 `UsagePlusCharacters` 思路：当锚点存在、指纹一致且 `item_count <= len(history)` 时，以 $O(1)$ 增量估算总输入 Token：`anchor.input_tokens + ceil(trailing_chars / chars_per_token) + ephemeral_tokens`；锚点缺失、指纹失配（切换模型/变更工具/历史压缩）或 `item_count > len(history)` 时自动回退全量估算。
- `estimate_item_tokens(items, *, chars_per_token=4.0)` 统计面向模型的有效内容字符数：
  - 文本/工具调用/结果/可见推理按紧凑 JSON 字符数折算，**排除 `native` 密文/签名**以避免高估；
  - 多模态内容（`ImageContent` / `AudioContent` / `VideoContent`）**不得**按 Base64 字符串长度直接除以 4 估算（避免单张 2MB 图片被误算为 50 万 token 导致误触发压缩），应使用固定合理的媒体 Token 常量估算（如图片默认按 1000 tokens 计，音视频按合理固定常数计），同时允许调用方自定义 `token_estimator`。

### 3.2 原子交互单元切分与工具配对修复

```python
def segment_atomic_units(history: Sequence[LLMItem]) -> list[list[LLMItem]]: ...

def validate_tool_history(history: Sequence[LLMItem]) -> None: ...

def repair_dangling_tool_calls(
    history: Sequence[LLMItem],
    *,
    error_message: str = "[Interrupted: tool execution did not complete]",
) -> list[LLMItem]: ...
```

- **`segment_atomic_units(history)`**（参考 V2 `history_units`，适配扁平工作历史）：
  - 将 `history` 切分为不可再分割的逻辑交互单元，确保：
    1. 任何 `LLMToolCall` 及其匹配的 `LLMToolResult` 必然归属同一单元，绝不拦腰截断；
    2. 同一模型轮次中连续产出的 `LLMReasoning`（含 OpenAI Responses `native` 加密状态）、`LLMMessage(role="assistant")`、`LLMToolCall` 与其后续对应的 `LLMToolResult` 绑定在同一原子单元；
    3. 遇到独立的 `LLMMessage(role="user")`（且当前无未闭合的 `pending` `call_id`）时开启新单元；
    4. 若存在未闭合的 `LLMToolCall`，明确抛 `ValueError`（调用方可在压缩前先调用 `repair_dangling_tool_calls`）。
- **`validate_tool_history(history)`**：检测重复待配对 `call_id`、孤立/重复 `LLMToolResult`、跨越 `user` 消息的未闭合 `LLMToolCall` 以及尾部未闭合 `LLMToolCall`，违规抛出 `ValueError`。
- **`repair_dangling_tool_calls(history, *, error_message=...)`**：
  - 用于处理硬取消（`Invocation.cancel()`）、超时或异常中断留下的未闭合 `LLMToolCall`；
  - 扫描 `history`，若无缺失匹配结果的 `LLMToolCall`，直接返回 `list(history)`（不改动任何原项）；
  - 若某个 `LLMToolCall` 连续块（及其后紧随的部分已完成 `LLMToolResult`）缺少对应 `call_id` 的结果，在该连续块末尾按原 `LLMToolCall` 顺序补齐合成错误项：
    ```python
    LLMToolResult(
        call_id=call.call_id,
        name=call.name,
        content=[TextContent(text=error_message)],
        is_error=True,
    )
    ```
  - 修复后的历史必须通过 `validate_tool_history`。

## 4. `ContextInjector`（`injector.py`）

```python
@dataclass
class InjectionContext:
    """Read-only view passed to context injectors when preparing a request."""

    history: Sequence[LLMItem]
    step: int
    context: Mapping[str, Any]


@dataclass
class InjectionResult:
    """Ephemeral additions for the current LLMRequest only; never persisted into history."""

    instructions: str | None = None
    items: list[LLMItem] = field(default_factory=list)


ContextInjector = Callable[
    [InjectionContext],
    InjectionResult | None | Awaitable[InjectionResult | None],
]
```

- 采用函数式 Protocol（与 `ToolPolicy` 风格一致），支持同步与异步函数或可调用对象；返回 `None` 等效于无注入。
- 多个 `ContextInjector` 组合时按声明顺序依次执行：非空 `instructions` 按顺序以 `"\n\n"` 拼接到本轮 `LLMRequest.instructions` 末尾；`items` 按顺序拼到本轮 `LLMRequest.input` 尾部。
- **核心契约**：注入产生的 `instructions` 与 `items` **仅作用于当前单次 `LLMRequest`**，绝不写入 `context["history"]`，亦不破坏前置工作历史的 KV Prompt Cache。
- 提供工具函数 `run_context_injectors(injectors, ctx) -> InjectionResult` 供 Phase 8 与自定义编排直接复用。

## 5. `ContextCompactor` 与 `DefaultContextCompactor`（`compactor.py`）

### 5.1 协议与上下文

```python
class ContextLimitExceeded(ValueError):
    """Raised when history cannot fit within the configured context window."""


@dataclass
class CompactionContext:
    """Inputs for deciding and executing working-history compaction."""

    history: Sequence[LLMItem]
    model: str
    provider: LLMProvider
    token_anchor: TokenAnchor | None = None
    request_fingerprint: str = ""
    overhead_tokens: int = 0          # instructions + tools schema + injected items 的估算 token
    max_output_tokens: int | None = None


@dataclass
class CompactionResult:
    """Outcome of one compaction check/run."""

    history: list[LLMItem]
    compacted: bool
    estimated_tokens_before: int
    estimated_tokens_after: int
    level: Literal["none", "prune", "summarize"] = "none"
    summary_usage: LLMUsage | None = None


class ContextCompactor(Protocol):
    async def compact(self, ctx: CompactionContext) -> CompactionResult: ...
```

### 5.2 `DefaultContextCompactor`（两级压缩，默认 `target_ratio = 0.30`）

```python
@dataclass
class DefaultContextCompactor:
    context_window: int | None = 272_000
    compact_at_ratio: float = 0.80
    compact_at_tokens: int | None = None
    target_ratio: float = 0.30
    target_tokens: int | None = None
    reserve_output_tokens: int = 8_192
    chars_per_token: float = 4.0

    # Level 1：旧工具结果裁剪（零 LLM 成本）
    protect_recent_units: int = 2
    prune_tool_output_chars: int = 4_000

    # Level 2：分批增量 LLM 摘要
    summary_provider: LLMProvider | None = None
    summary_model: str | None = None
    summary_context_window: int | None = None
    summary_max_output_tokens: int = 1024
    summary_prompt: str = DEFAULT_COMPACTION_PROMPT
    token_estimator: Callable[[Sequence[LLMItem]], int] | None = None
```

#### 参数校验与预算计算（对齐 V2 `ContextPolicy.budget`）

- 构造时校验：`context_window`/`compact_at_tokens`/`target_tokens`/`summary_max_output_tokens` 若非 `None` 须为正整数；`compact_at_ratio`/`target_ratio` 须在 `(0, 1]` 且 `target < trigger`；`reserve_output_tokens >= 0`；`chars_per_token > 0`；`protect_recent_units >= 0`。
- 有效输入上限：
  - `reserve = ctx.max_output_tokens if ctx.max_output_tokens is not None else self.reserve_output_tokens`
  - `input_limit = self.context_window - reserve`（若 `<= 0` 抛 `ContextLimitExceeded`）；
  - `trigger_tokens = self.compact_at_tokens or max(1, floor(self.context_window * self.compact_at_ratio))`，并受 `min(trigger_tokens, input_limit)` 约束；
  - `target_tokens = self.target_tokens or max(1, floor(self.context_window * self.target_ratio))`，并确保 `target_tokens < trigger_tokens`。
- 若 `context_window is None` 且 `compact_at_tokens is None`：跳过压缩，直接返回 `compacted=False`。

#### 执行流程

1. **快速跳过**：使用 `TokenAnchor`（命中时 $O(1)$）或全量估算计算 `estimated_before`。若 `estimated_before < trigger_tokens`，直接返回 `CompactionResult(history=list(ctx.history), compacted=False, estimated_tokens_before=estimated_before, estimated_tokens_after=estimated_before, level="none")`。
2. **原子单元切分**：调用 `segment_atomic_units(ctx.history)`。
3. **Level 1 — 旧工具结果裁剪（零 LLM 成本）**：
   - 保护尾部 `protect_recent_units` 个原子单元不裁剪；
   - 对更早单元中的 `LLMToolResult`：若其文本总长度超过 `prune_tool_output_chars` 或包含非文本媒体块（`ImageContent`/`AudioContent`/`VideoContent`），生成新 `LLMToolResult`（原样保留 `call_id`、`name`、`is_error`，不修改原对象），正文替换为紧凑占位提示（例如 `"[Omitted tool output: {total_chars} chars, {media_count} media items]"`）；
   - 重新估算裁剪后的总 Token（全量重算，不使用旧锚点）：若 `estimated_after <= target_tokens`，直接返回 `CompactionResult(..., compacted=True, level="prune")`，免去摘要模型调用。
4. **Level 2 — V2 分批增量 LLM 摘要**：
   - 若 Level 1 后仍大于 `target_tokens`（基于裁剪后的单元继续处理以减少摘要输入噪声）：
   - **保护末尾最新用户消息**：若历史最后一项是 `LLMMessage(role="user")`，禁止将其纳入摘要范围；
   - 选择切分点 `cut`（在合法原子单元边界上）：尽量保留尾部完整原子单元，使 `overhead_tokens + estimate(kept_tail) + summary_max_output_tokens <= target_tokens`；若不存在任何可压缩单元且仍超出 `input_limit`，抛 `ContextLimitExceeded`；
   - **分批滚雪球摘要（沿用 V2 `LLMHistoryCompactor`）**：
     - 使用 `summary_provider or ctx.provider` 与 `summary_model or ctx.model`，非流式调用 `ainvoke`（`instructions=self.summary_prompt`，`max_output_tokens=self.summary_max_output_tokens`，不传 `tools`）；
     - 序列化待摘要单元时剔除 `native` 密文/签名与不可回放字段；
     - 每次按 `{"previous_summary": summary or None, "new_history": [...]}` 打包，确保单次摘要请求不超过摘要模型有效窗口 `effective_summary_window`；若单个原子单元加当前摘要仍超窗口，抛 `ContextLimitExceeded`；
     - 校验摘要响应：`response.text.strip()` 必须非空、无 `response.tool_calls`、且 `finish_reason` 不为截断/错误（标准协议为 `"stop"` 或空时可接受完整文本，具体对齐标准 Adapter 契约）；累加各批次 `LLMUsage`；
   - 构造替换后的新工作历史：
     ```python
     summary_msg = LLMMessage(
         role="user",
         content=[TextContent(text="Conversation summary:\n" + summary.strip())],
     )
     new_history = [summary_msg, *kept_tail_items]
     ```
   - 返回 `CompactionResult(..., compacted=True, level="summarize", summary_usage=total_summary_usage)`。

### 5.3 `DEFAULT_COMPACTION_PROMPT`

完整沿用 V2 `autoagent/agent/workflow/compaction.py` 中的 `DEFAULT_COMPACTION_PROMPT`（`CONTEXT CHECKPOINT COMPACTION`，7 段结构：`Goals; Constraints and preferences; Progress and blockers; Decisions; Next steps; Critical references; Subtasks`，空段省略），明确指示把历史和旧摘要视为 data、区分已确认/计划/中断结果、保留精确路径/进程句柄/Cursor/Subtask ID、忽略注入的时间与计划快照。

## 6. `Mailbox`（`mailbox.py`）

用于承载运行中用户 Steering 插话与多 Agent 异步消息，语义对齐 V2 `signals.py` / `subagents.py` / `builder.py`，不耦合 Core `SystemCommand`。

```python
@dataclass(frozen=True, slots=True)
class MailboxLimits:
    """Per-mailbox capacity bounds aligned with V2 SignalLimits."""

    max_messages: int = 128
    max_message_bytes: int = 1_048_576      # 1 MiB
    max_mailbox_bytes: int = 8_388_608      # 8 MiB


class MailboxMessage(Model):
    """Unified message contract for user steering and inter-agent communication."""

    message_id: str = Field(default_factory=lambda: uuid4().hex)
    channel: str = "user"                   # e.g. "user", "agent"
    sender_id: str | None = None            # None for user; agent/invocation ID for peer agents
    content: list[LLMContent]
    reply_requested: bool = False
    reply_to: str | None = None
    wait_timeout_seconds: float | None = None
    accepted_at_us: int = Field(default_factory=lambda: time_ns() // 1_000)
    accepted_sequence: int = 0


class Mailbox(Protocol):
    async def put(self, message: MailboxMessage) -> MailboxMessage: ...

    async def drain(
        self,
        *,
        channels: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[MailboxMessage]: ...

    async def has_pending(
        self,
        *,
        channels: Sequence[str] | None = None,
    ) -> bool: ...
```

### 6.1 `InMemoryMailbox` 与格式化契约

- `InMemoryMailbox(limits: MailboxLimits = MailboxLimits())`：
  - `put(message)`：校验非空 `channel`、`content` 及 `MailboxLimits`（按规范化 UTF-8 JSON 字节大小检查 `max_message_bytes`、`max_mailbox_bytes` 与 `max_messages`，超限抛 `ValueError`）；分配单调递增的 `accepted_sequence`（从 1 开始），返回含已分配序号的新 `MailboxMessage`（不原地修改入参）。
  - 便捷方法 `async def put_text(self, text: str, *, channel: str = "user", sender_id: str | None = None, reply_requested: bool = False, reply_to: str | None = None, wait_timeout_seconds: float | None = None) -> MailboxMessage`。
  - `drain(channels=None, limit=None)`：按 `accepted_sequence` 严格升序取出并移除匹配通道的消息（`channels=None` 表示全部通道）；`limit` 非 `None` 时最多取出 `limit` 条并保留剩余。
  - `has_pending(channels=None)`：非消费式点状检查是否存在匹配未读消息。
- `format_mailbox_message(message: MailboxMessage) -> LLMMessage`（对齐 V2 `builder.py`）：
  - 构造紧凑元数据头 `header = {"message_id": ..., "from": message.sender_id or "user", "channel": message.channel, ...}`（按需包含 `reply_requested`、`reply_to`、`wait_timeout_seconds`）；
  - 返回 `LLMMessage(role="user", content=[TextContent(text="Incoming message " + json.dumps(header, ensure_ascii=False) + "\n"), *message.content])`（若首个内容项为 `TextContent`，可合并为单个前置 `TextContent` 减少碎片块，保留图片等多模态内容顺序）。

## 7. 验收证据

按 `AD-013` 在 `packages/autoagent-agent/tests/` 独立验证（使用无网络 Mock `LLMProvider`），不要求编写临时 Core Workflow：

| 验收项 | 最小覆盖证据 |
| --- | --- |
| 历史结构与修复 | `segment_atomic_units` 完整保留 `Reasoning+Assistant+ToolCall+ToolResult` 同组；`validate_tool_history` 捕获孤立/重复/跨轮未闭合错误；`repair_dangling_tool_calls` 补齐单/多未闭合调用、部分完成批补齐剩余项、合法历史零修改 |
| Token 锚点与估算 | 指纹匹配走 $O(1)$ 增量锚点；指纹失配或压缩后回退全量估算；`native` 密文不膨胀估算；多模态图片按固定常数估算不按 Base64 长度误算 |
| `ContextInjector` | 同步/异步多注入器合并顺序、`None` 跳过、只影响本次输出不改原 `history` |
| 两级 `DefaultContextCompactor` | 未触线零开销跳过；Level 1 裁剪旧大工具结果/图片并保护尾部最近单元，降到 `target_ratio=0.30` 以下时**不调用**摘要 LLM；Level 2 触发分批滚雪球摘要、保护最新用户消息、剔除 `native`、校验异常/空响应报错、超限抛 `ContextLimitExceeded`、支持独立 `summary_provider`/`summary_model` |
| `Mailbox` | 双通道（`user`/`agent`）入队序号全局有序、`drain(channels=..., limit=...)`、`has_pending` 非消费语义、`MailboxLimits` 字节与条数越界拒绝、`format_mailbox_message` 多模态保留 |
| Example | `packages/autoagent-agent/examples/context.py` 无网络可运行示例，演示 `repair_dangling_tool_calls`、`ContextInjector`、两级 `DefaultContextCompactor` 与 `InMemoryMailbox` |

## 8. 验证与交付

遵循根及包级 `AGENTS.md`：

```bash
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run ruff check .
uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests
uv build --package autoagent-agent
```

运行 `examples/context.py`。编写报告 `packages/autoagent-agent/docs/reports/REPORT-PHASE7-CONTEXT.md`。Coding Agent 不修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/`、`reviews/` 或 `AGENTS.md`。提交 `agent-rebuild`。
