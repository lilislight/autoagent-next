# Core — Invocation Runtime Bindings

## 1. 背景与目标

2026-12-23 负责人确认在 Core 维护阶段补充通用 `Runtime Bindings` 能力，并于实施前审查对齐（审查基线 `81f91c4`）确认 P1-1、P1-2、P2-1、P2-2、P3 五项细化契约。开发分支 `core-dev`，初始需求基线 `8e18f6c99b3b3fa19765c5dc14dedcc3274bb325`（已验收 `Invocation Result Context` 基线 `b53e5c02a8ba6aca75f42b067f427f4da1251a21`，生产源码树 `773db43b1061b767d4c5b88676fc46ab7a676b1d`）。遵守根目录 `AGENTS.md` 与 Core 既有契约；不合并 `agent-rebuild` 或 `host`。

同一份已编译的 `WorkflowIR` 常被多个独立 `Invocation` 并发复用（例如多会话 Agent、多租户工作流）。现有 `Invocation.context` 承载可持久化、会进入 `InvocationResult.context` 与 `checkpoint()` 的业务数据；但不可序列化的运行期外部对象（如 HTTP Provider、ToolSet、Mailbox、依赖容器或服务句柄）不应混入业务 `Context`，也不宜为每次执行重新编译一份绑定闭包的 Workflow。

本专项维护在 Core 提供最小、通用的 `Invocation` 级只读运行时对象绑定通道，并同步修正嵌套独立 `Invocation` 的外层 `RuntimeAPI` 隔离边界：

- 创建或恢复 `Invocation` 时传入可选 `bindings: Mapping[str, Any] | None = None`；
- Operator 执行期间通过现有 `RuntimeAPI.current().bindings` 读取只读视图；
- 独立创建并执行的嵌套 `Invocation` 与外层 `RuntimeAPI` 及 `bindings` 严格隔离；
- Core 不自动将 `bindings` 采集或发布至业务 `Context`、事件、结果及 `Checkpoint`，并在 Segment/Slot 退出、`unload()` 与终态解除引用。

依据 `DESIGN.md` §7、§9、§11、§12.4 与 `DEC-042`（延续 `DEC-011`、`DEC-021`、`DEC-027`、`DEC-036` R13、`DEC-038`、`DEC-041`）。

## 2. 公开契约

```python
invocation = Invocation(
    workflow,
    input=value,
    context={"history": []},
    bindings={"agent": deps},
)

# Checkpoint 恢复与重新绑定
invocation.load(checkpoint, bindings={"agent": deps})
restored = Invocation.from_checkpoint(workflow, checkpoint, bindings={"agent": deps})

# Operator 内读取
def my_operator(value: str) -> str:
    deps = RuntimeAPI.current().bindings["agent"]
    ...
```

### 2.1 `Invocation` 构造与恢复签名

- `Invocation.__init__`、`Invocation.load`、`Invocation.from_checkpoint` 均增加 keyword-only 可选参数 `bindings: Mapping[str, Any] | None = None`，默认 `None`，保持所有既有调用方式 100% 兼容。
- 构造与恢复校验：
  - `bindings is None` 等效于空映射；
  - 非 `None` 时须为 `Mapping`，且所有顶层键必须严格为 `str`（`type(key) is str`）；非法类型或非字符串键抛出 `ContractError`（复用 `prepare_context` 相同的顶层契约校验风格）；
  - 仅复制顶层映射容器（浅拷贝为只读 `MappingProxyType`），**绝不**深拷贝、冻结、校验或编码绑定的值对象，保持外部对象的原生引用与行为。
- 失败原子性：`load` 若因 Checkpoint 校验失败或 `bindings` 契约校验失败报错，不得发布部分状态或残留旧/新 `bindings`。

### 2.2 `RuntimeAPI.bindings` 访问语义

- `RuntimeAPI` 新增只读属性 `bindings -> Mapping[str, Any]`，返回该 `Invocation` 当前绑定的只读 `MappingProxyType`（未传入 `bindings` 时返回共享空 `MappingProxyType({})`）。
- 访问归属检查与 `RuntimeAPI.current()` / `suspend()` 保持一致：
  - 仅在活跃的 Operator Segment（Entry、Continuation、Stream 执行及同 Task 嵌套调用/普通 `await`）内可读；
  - 离开当前 Segment、跨 Task 派生或过期 `RuntimeAPI` 实例调用 `api.bindings` 抛出 `_RuntimeAPIError`（`ContractError` 子类），与 `suspend()` 的边界校验一致；
  - **流式 Segment 延续 `DEC-036` R13**：有效流式 Segment 内的 Generator、`StreamReducer`、`chunk` 阶段 `UserEventMapper` 与 `chunk` 交付时的 `UserEventHandler` 保留现有 `RuntimeAPI` 可见性，允许读取 `bindings`；流式 Segment 仍禁止调用 `suspend()`，不做逐 Chunk 权限切换。
- 顶层映射为只读视图（禁止 `api.bindings["k"] = ...`）；外部绑定对象的可变属性由外部开发者自行管理，Core 不做锁、冻结或并发保护。
- `api.bindings` 属性读取本身受活跃 Segment 与 Task 归属校验；已经合法取得的 `MappingProxyType` 或业务对象引用不提供事后撤销能力。

### 2.3 Hook、SubWorkflow、嵌套独立 `Invocation` 与非目标边界

明确区分以下执行关系的 `RuntimeAPI` 与 `bindings` 可见性：

| 执行场景 | `RuntimeAPI` 与 `bindings` 语义 |
| --- | --- |
| 同一 Operator 内普通嵌套函数调用 | 共享当前 `RuntimeAPI` 与 `bindings` |
| 同一 Segment 内普通 `await` | 共享当前 `RuntimeAPI` 与 `bindings` |
| 编译展开的 `SubWorkflow` | 属于同一 `Invocation`，共享所属 `Invocation` 的 `bindings`（多模块可用不同 key 区分） |
| 有效流式 Segment 内的 `StreamReducer` / `chunk` Mapper / `chunk` Handler | 延续 `DEC-036` R13，保留现有 `RuntimeAPI` 可见性，可读 `bindings`，仍禁止 `suspend()` |
| 普通同步 Hook（`InputMapping`/`OutputBinding`/`Condition`/`Aggregation`）与非流式阶段 `UserEventMapper` | 不获得 `RuntimeAPI` 与 `bindings`；Hook Context 与 `UserEventContext` 不新增 `bindings` 字段 |
| 派生后台 `asyncio.Task` | 不自动获得 `RuntimeAPI` 访问权限 |
| 独立创建并执行的嵌套 `Invocation` | **完全隔离外层 `RuntimeAPI` 与 `bindings`**，仅使用内层自身绑定与权限边界 |

#### 独立嵌套 `Invocation` 隔离契约（本次专项一并修复）

当外层活跃 Operator 在同一 `asyncio.Task` 中直接创建、驱动或控制另一个独立 `Invocation` 时（例如 Sub-Agent 工具内执行独立 `Invocation`）：

- **必须隔离的边界**：在内层 `Invocation` 执行以下操作期间，Core 须将外层活跃的 Segment `RuntimeAPI` 上下文（`ContextVar`）临时隔离（置空），无论正常返回、业务异常还是 `CancelledError`，均在 `finally` 中恢复原先的外层访问能力：
  1. 构造与事件初始化：`Invocation.__init__` 中的事件配置与 `InvocationCreated` 同步交付；
  2. 执行驱动：`Invocation.run()` / `_drive()` 全过程（覆盖内层所有同步 Hook、路由结算、两类 Event 交付与清理；内层各 Operator 在各自 `_run_slot` 中建立内层独立的 `RuntimeAPI`）；
  3. 外部控制与响应：`Invocation.pause()`、`cancel()`、`resume()`、`respond()`（覆盖参数校验、响应提交、清理与 `SuspensionResponded` / `responded` Mapper 等同步回调）；
  4. 状态管理：`checkpoint()`、`unload()`、`load()`、`from_checkpoint()`。
- **内层语义**：
  - 内层 Operator 仅能通过自身 `RuntimeAPI` 读取内层 `bindings`；内层未传 `bindings` 时获得空映射，绝不继承外层 `bindings`；
  - 内层同步 Hook（`InputMapping`/`OutputBinding`/`Condition`/`Aggregation`）与非流式 Event 回调不可访问外层 `RuntimeAPI`（不得读取外层 `bindings` 或误调外层 `suspend()`）。
- **明确不隔离的边界**：
  - `invocation.result` 与 `invocation.watch()` 属于只读观察，不执行被观察 `Invocation` 的用户 Hook 或事件回调；尤其 `watch()` 为异步生成器，绝不跨越 `yield` 遮蔽调用方自己的 `RuntimeAPI`。
- **保持合法组合**：不禁止在 Operator 内直接创建与运行嵌套独立 `Invocation`，不新增必须派生独立 Task 等限制，不引入跨 `Invocation` 的依赖继承机制。
- **无动态替换 API**：Core 不提供 `invocation.set_bindings(...)` 或热替换顶层 `bindings` 的方法；运行期可变的业务配置可通过绑定的可变对象（如 `AgentDeps`、`ToolSet`）由外部自行更新。

## 3. 隔离边界、开发者责任与引用生命周期

### 3.1 Core 自动行为与开发者主动传递边界

| 边界 | Core 自动行为契约 |
| --- | --- |
| `checkpoint()` | Core **不自动包含** `bindings`；Checkpoint 结构与 `version: 1` 保持不变，绝不尝试访问或序列化绑定对象 |
| `unload()` | 立即释放 `Invocation` 对 `bindings` 的引用，不得滞留外部服务对象 |
| `load()` / `from_checkpoint()` | 仅使用本次调用显式传入的新 `bindings`（未传则为空映射），不保留卸载前的旧绑定 |
| `InvocationResult` | Core **不自动暴露** `bindings`（`outputs`/`context`/`errors`/`state` 均不变） |
| `watch()` | `bindings` 不属于可观察状态，不触发任何 Watch 通知 |
| `RuntimeEvent` / `UserEvent` | Core **不自动采集、不记录** `bindings`（即便 `runtime_event_level="full"` 也不进入 `InvocationCreated.data`） |
| 终态（`completed`/`failed`/`cancelled`） | 随终态 `RuntimeState` 清理**立即释放** `bindings` 引用；与 `Context`（默认产物）不同，终态 `Invocation` 与 `InvocationResult` 不得反向持有 `bindings` |

- **开发者主动传递责任边界**：上述隔离保证限定于 Core 自身的自动采集、持有及发布行为。若开发者主动将 `api.bindings` 映射或其中的绑定对象作为 Operator 输出、`ContextPatch`、`Suspension` request/output 或自定义 `UserEvent` data 传递，继续遵守既有原生业务数据契约（`DEC-027`、`DEC-029`），由开发者自行承担相应的数据所有权、资源生命周期、序列化及引用保留责任。Core 不为此进行递归扫描、对象来源追踪、引用替换或额外类型限制。
- **外部资源清理归外部**：Core 仅借用绑定对象引用，在 `unload()`、`cancel()` 或终态时只解除引用，**绝不**自动调用绑定对象的 `close()` / `aclose()` / `__aexit__()` 等清理方法。

### 3.2 过期 `RuntimeAPI`、`Suspension` 与派生 Task 的引用释放

访问权限失效与对象引用释放须分别保证：

- `RuntimeState` 持有当前驻存期的权威 `bindings`；
- 复用现有 Segment/Slot 访问机制传递绑定引用，避免将 `bindings` 长期直接保存在 `RuntimeAPI` 实例上；
- `RuntimeAPI.bindings` 读取时执行当前 Segment 身份及 Task 归属校验；
- Segment 或 Slot 退出时解除不再必要的绑定引用，避免外部持有过期 `RuntimeAPI`、已返回的 `Suspension` 对象，或继承 `ContextVar` 的存活派生 Task 间接持有整个绑定集合；
- 不因引用释放提前破坏仍在合法执行或协作清理中的 Segment。具体内部字段布局由 Coding Agent 按现有实现择简设计。

## 4. 实施范围与性能约束

- 仅修改必要的 `suspension.py`、`values.py`（或等价顶层映射校验 helper）、`runtime/state.py`、`runtime/runtime.py`、`executor/unit.py` 及相关测试；不改动 Compiler、Scheduler、Checkpoint Schema、Events、Watch、FailurePolicy 或公开错误体系。
- 可验证的结构与性能约束：
  - 未配置 `bindings` 时复用共享空 `MappingProxyType`；
  - 仅在构造或恢复时进行必要的顶层校验与浅复制；
  - 不在每个 Node、Unit、Attempt、Segment 或 Chunk 复制 `bindings`；
  - 普通执行路径不遍历 `bindings`；
  - 不增加逐 Chunk 权限切换、后台 Task、历史缓存或额外运行期管理对象；
  - 未使用 `bindings` 时，代表性普通执行负载无明显性能退化；
  - 使用 `bindings` 时，访问成本与必要的归属校验及映射查找相称。
- 保持零第三方运行时依赖；禁止引入服务定位器、依赖注入框架、类型按类查找（`get(MyService)`）、作用域继承树、跨 Invocation 共享注册表或 Agent 专用绑定逻辑。

## 5. 测试与验收

保留全部既有回归，新增有意义的行为测试（推荐集中于 `packages/autoagent-core/tests/test_bindings.py` 或并入现有测试）：

1. **构造与契约校验**：省略 `bindings`、`bindings=None`、空映射、合法多键原生/不可序列化对象；非 Mapping 或非 `str` 键（含 `str` 子类严格类型检查，与 `prepare_context` 一致）抛 `ContractError`；修改调用方原始 dict 不影响已构造 `Invocation` 的顶层 `bindings`；`RuntimeAPI.current().bindings` 顶层只读不可原地赋值。
2. **Segment 与流式可见性边界**：
   - 同步/异步 Entry、命名 Continuation、同 Task 嵌套函数调用与普通 `await`、Map 多 Unit 并发、Loop 多轮均可读 `bindings`；
   - 有效流式 Segment 内的 Generator、`StreamReducer`、`chunk` 阶段 `UserEventMapper` 与 `chunk` `UserEventHandler` 可读 `bindings` 且仍禁止 `suspend()`；
   - 普通同步 Hook（`InputMapping`/`OutputBinding`/`Condition`/`Aggregation`）与非流式阶段 `UserEventMapper` 不可访问 `RuntimeAPI`；
   - Segment 结束后、非活跃上下文、派生后台 Task 中通过旧 `api.bindings` 读取抛 `ContractError`。
3. **独立嵌套 `Invocation` 隔离与 `SubWorkflow` 共享**：
   - 同一编译 `WorkflowIR` 并发运行多个 `Invocation`（各自绑定不同对象）互不串扰；`SubWorkflow` 内部 Operator 正确读取外层 `Invocation` 的 `bindings`；
   - 在外层 Operator 内直接创建、驱动、控制（`run`/`pause`/`cancel`/`resume`/`respond`/`checkpoint`/`unload`/`load`/`from_checkpoint`）另一独立内层 `Invocation`：
     - 内层 Operator 仅见内层 `bindings`（未传则为空映射，不继承外层）；
     - 内层 `InputMapping`/`OutputBinding`/`Condition`/`Aggregation`、内层 `InvocationCreated`/`SuspensionResponded`/非流式 `UserEventMapper` 及对应 Handler 均不可访问外层 `RuntimeAPI`；
     - 内层正常结束、业务失败或抛出异常/取消退出后，外层 Operator 原先的 `RuntimeAPI` 与 `bindings` 完好恢复且可继续合法使用（含 `suspend()`）；
     - 外部在活跃 Operator 内读取内层 `result` 或消费 `watch()` 迭代时，不破坏外层 `RuntimeAPI` 可见性。
4. **Checkpoint / Unload / Load 隔离与重绑定**：包含不可序列化对象（如带锁/文件句柄/闭包对象）的 `bindings` 可在 `created`/`paused`/`suspended` 边界正常 `checkpoint()`；Checkpoint dict 中不含 `bindings` 字段且 `version == 1`；`load()` 与 `from_checkpoint()` 未传 `bindings` 为空、传入新 `bindings` 后 Continuation 恢复可见新绑定；`load()` 失败不污染原状态；`InvocationResult`、`RuntimeEvent`（含 `full` 级别 `InvocationCreated`）与 `UserEvent` 不自动包含 `bindings`；开发者主动将绑定对象作为业务输出返回时按普通原生对象正常工作。
5. **引用释放生命周期（`weakref` 验证）**：在开发者未主动保留 `bindings` 映射或其中业务对象的前提下，使用 `weakref` 验证以下 6 种场景均不滞留绑定对象：
   1. 外部保留已经过期的 `RuntimeAPI` 实例；
   2. 外部保留此前返回的 `Suspension` 对象；
   3. 继承 `ContextVar` 的派生 Task 在原 `Invocation` 结束后仍然存活；
   4. 外部保留终态 `Invocation`、`InvocationResult` 或旧 Watch Result；
   5. `unload()` 后外部继续持有 Checkpoint 和旧 Result；
   6. 正常完成（`completed`）、业务失败（`failed`）、显式取消（`cancelled`）及 native cancellation。
6. **小规模性能对照**：对照未配置 `bindings` 与配置/读取 `bindings` 下的普通执行、Map、多 Segment 与 Stream 负载，确认未配置路径无明显退化，无需重跑完整历史 Benchmark。

按 `AGENTS.md` 执行验证：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-core/tests
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests
uv run pytest
uv run ruff check .
uv run ruff format --check packages/autoagent-core/src packages/autoagent-core/tests
uv build --package autoagent-core
```

并运行 Core 三平台 GitHub Actions CI。编写实现报告 `packages/autoagent-core/docs/reports/REPORT-RUNTIME-BINDINGS.md`（记录变更、隔离边界、引用释放、测试、小规模性能对照与 CI 证据）。Coding Agent 不修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/`、`reviews/` 或 `AGENTS.md`。提交 `core-dev`，等待 Review 与负责人验收后合入 `main`。
