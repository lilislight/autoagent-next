# Core — Invocation Runtime Bindings

## 1. 背景与目标

2026-12-23 负责人确认在 Core 维护阶段补充通用 `Runtime Bindings` 能力。开发分支 `core-dev`，需求基线 `8e18f6c99b3b3fa19765c5dc14dedcc3274bb325`（已验收 `Invocation Result Context` 基线 `b53e5c02a8ba6aca75f42b067f427f4da1251a21`，生产源码树 `773db43b1061b767d4c5b88676fc46ab7a676b1d`）。遵守根目录 `AGENTS.md` 与 Core 既有契约；不合并 `agent-rebuild` 或 `host`。

同一份已编译的 `WorkflowIR` 常被多个独立 `Invocation` 并发复用（例如多会话 Agent、多租户工作流）。现有 `Invocation.context` 承载可持久化、会进入 `InvocationResult.context` 与 `checkpoint()` 的业务数据；但不可序列化的运行期外部对象（如 HTTP Provider、ToolSet、Mailbox、依赖容器或服务句柄）不应混入业务 `Context`，也不宜为每次执行重新编译一份绑定闭包的 Workflow。

本专项维护在 Core 提供最小、通用的 `Invocation` 级只读运行时对象绑定通道：

- 创建或恢复 `Invocation` 时传入可选 `bindings: Mapping[str, Any] | None = None`；
- Operator 执行期间通过现有 `RuntimeAPI.current().bindings` 读取只读视图；
- `bindings` 严格与业务 `Context`、事件、结果及 `Checkpoint` 隔离，不进入序列化或公开结果，在 `unload()` 与终态自动释放。

依据 `DESIGN.md` §7、§9、§11、§12.4 与 `DEC-042`（延续 `DEC-011`、`DEC-021`、`DEC-038`、`DEC-041`）。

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
  - **流式 Segment 允许读取 `RuntimeAPI.current().bindings`**（与 `DEC-036` R13 保留流式 Segment 的 `RuntimeAPI` 可见性一致；流式 Segment 仍禁止调用 `suspend()`）。
- 顶层映射为只读视图（禁止 `api.bindings["k"] = ...`）；外部绑定对象的可变属性由外部开发者自行管理，Core 不做锁、冻结或并发保护。

### 2.3 Hook、SubWorkflow 与非目标边界

- **同步 Hook 边界不变**：`InputMapping`、`OutputBinding`、`Condition`、`Aggregation` 及 `UserEventMapper` 不获得 `RuntimeAPI` 或 `bindings`（也不向各 Hook Context 新增 `bindings` 字段）。需要访问运行期外部对象的逻辑位于普通 Operator 内，并通过输出或 `OutputBinding` 驱动后续同步路由。
- **`SubWorkflow` 天然共享**：编译期展开的 `SubWorkflow` 属于同一个 `Invocation`，其内部 Operator 共享该 `Invocation` 的 `bindings`（上层多模块组合可通过不同 key 区分，如 `bindings={"planner": ..., "coder": ...}`）。
- **无动态修改 API**：Core 不提供 `invocation.set_bindings(...)` 或热替换顶层 `bindings` 的方法；运行期可变的业务配置可通过绑定的可变对象（如 `AgentDeps`、`ToolSet`）由外部自行更新。

## 3. 与 Checkpoint、Result、Events、Watch 及生命周期的隔离

| 边界 | `bindings` 行为契约 |
| --- | --- |
| `checkpoint()` | **不包含** `bindings`；Checkpoint 结构与 `version: 1` 保持不变，绝不尝试访问或序列化绑定对象 |
| `unload()` | 立即释放 `Invocation` 对 `bindings` 的引用，不得滞留外部服务对象 |
| `load()` / `from_checkpoint()` | 仅使用本次调用显式传入的新 `bindings`（未传则为空映射），不保留卸载前的旧绑定 |
| `InvocationResult` | **不暴露** `bindings`（`outputs`/`context`/`errors`/`state` 均不变） |
| `watch()` | `bindings` 不属于可观察状态，不触发任何 Watch 通知 |
| `RuntimeEvent` / `UserEvent` | **不采集、不记录** `bindings`（即便 `runtime_event_level="full"` 也不进入 `InvocationCreated.data`） |
| 终态（`completed`/`failed`/`cancelled`） | 随终态 `RuntimeState` 清理**立即释放** `bindings` 引用；与 `Context`（默认产物）不同，终态 `Invocation` 与 `InvocationResult` 不得反向持有 `bindings` |

- **资源生命周期归外部**：Core 仅借用绑定对象引用，在 `unload()`、`cancel()` 或终态时只解除引用，**绝不**自动调用绑定对象的 `close()` / `aclose()` / `__aexit__()` 等清理方法。

## 4. 实施范围与性能约束

- 仅修改必要的 `suspension.py`、`values.py`（或等价顶层映射校验 helper）、`runtime/state.py`、`runtime/runtime.py`、`executor/unit.py` 及相关测试；不改动 Compiler、Scheduler、Checkpoint Schema、Events、Watch、FailurePolicy 或公开错误体系。
- 热路径零额外开销：
  - 未传入 `bindings` 时共享常量空 `MappingProxyType`，不在每个 Node / Unit / Segment 复制映射；
  - 不在普通执行路径中遍历 `bindings`；
  - 保持零第三方运行时依赖。
- 禁止引入服务定位器、依赖注入框架、类型按类查找（`get(MyService)`）、作用域继承树、跨 Invocation 共享注册表或 Agent 专用绑定逻辑。

## 5. 测试与验收

保留全部既有回归，新增有意义的行为测试（推荐集中于 `packages/autoagent-core/tests/test_bindings.py` 或并入现有测试）：

1. **构造与契约校验**：省略 `bindings`、`bindings=None`、空映射、合法多键原生/不可序列化对象；非 Mapping 或非 `str` 键（含 `str` 子类严格类型检查，与 `prepare_context` 一致）抛 `ContractError`；修改调用方原始 dict 不影响已构造 `Invocation` 的顶层 `bindings`；`RuntimeAPI.current().bindings` 顶层只读不可原地赋值。
2. **Segment 访问边界**：同步/异步 Entry、命名 Continuation、Map 多 Unit 并发、Loop 多轮、Stream（含 Chunk 迭代与 Reducer）内均可读 `bindings`；Segment 结束后、非活跃上下文、派生后台 Task 中通过旧 `api.bindings` 读取抛 `ContractError`；同步 Hook（`InputMapping`/`OutputBinding`/`Condition`/`Aggregation`）与 `UserEventMapper` 内不可访问 `RuntimeAPI`。
3. **SubWorkflow 共享与多 Invocation 隔离**：同一编译 `WorkflowIR` 并发运行多个 `Invocation`（各自绑定不同对象）互不串扰；`SubWorkflow` 内部 Operator 正确读取外层 `Invocation` 的 `bindings`。
4. **Checkpoint / Unload / Load 隔离与重绑定**：包含不可序列化对象（如带锁/文件句柄/闭包对象）的 `bindings` 可在 `created`/`paused`/`suspended` 边界正常 `checkpoint()`；Checkpoint dict 中不含 `bindings` 字段且 `version == 1`；`unload()` 后外部无引用时绑定对象可被 GC（`weakref` 验证）；`load()` 与 `from_checkpoint()` 未传 `bindings` 为空、传入新 `bindings` 后 Continuation 恢复可见新绑定；`load()` 失败不污染原状态。
5. **终态释放与观察隔离**：`completed` / `failed` / `cancelled`（含 native cancellation）后绑定对象引用立即释放（`weakref` 验证）；`InvocationResult`、`RuntimeEvent`（含 `full` 级别 `InvocationCreated`）与 `UserEvent` 不含 `bindings`。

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

并运行 Core 三平台 GitHub Actions CI。编写实现报告 `packages/autoagent-core/docs/reports/REPORT-RUNTIME-BINDINGS.md`（记录变更、边界行为、测试与 CI 证据）。Coding Agent 不修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/`、`reviews/` 或 `AGENTS.md`。提交 `core-dev`，等待 Review 与负责人验收后合入 `main`。
