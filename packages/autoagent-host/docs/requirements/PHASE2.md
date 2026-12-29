# Phase 2 — 进程内 Host 运行时闭环

状态：设计已由负责人确认（2026-12-28），进入实施阶段。
开发分支：`host`。
依据：[DESIGN §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、HD-010、HD-011、根 `AGENTS.md`。

## 1. 目标与组织原则

在已验收的 Phase 1 `WorkflowRegistry` 基础上，实现纯进程内、可直接运行真实 Workflow 的最小 `Host` 运行时闭环，支持多 Workflow / 多版本托管、多 Invocation 并发前后台驱动、控制原语透传、Runtime Bindings 注入、轻量摘要/结果/Watch 观察以及优雅关闭。

组织原则：

- 保持接口与实现极简、直接，克制顶层导出；
- 复用已验收的 `WorkflowRegistry`（不破坏其独立同步用法及现有测试）；
- 严格信任 Core Control Matrix 与单 Event Loop 所有权，不在 Host 侧复制第二套 Invocation 状态机；
- 不提前构建空的 `Storage`、`Codec`、`EventPipeline` 占位抽象或冗余 DTO。

## 2. Host 构造、生命周期与全异步边界

- **构造**：`Host(workflows=(), *, registry=None, bindings=None)`（参数名可保持清晰简洁；不要求构造时已有运行中的 Event Loop）。
  - 若未传入 `registry`，内部创建新的 `WorkflowRegistry`；若传入外部 `registry`，直接使用该实例；
  - 可选 `bindings` 为 Host 级全局默认运行期依赖映射（按顶层 `str` 键校验并浅拷贝顶层容器，业务值原样借用，不深拷贝）。
- **只读属性**：提供 `registry` 只读访问及明确的生命周期状态指示（例如是否已启动、是否已关闭）。
- **启动与关闭**：
  - 提供 `async def start()`、`async def close()` 以及 `async with host:` 上下文管理协议；
  - `start()` 绑定当前运行的 asyncio Event Loop，并将构造时传入的初始 `workflows` 依次注册；若初始化注册失败，须保证状态干净不进入可用运行态；重复调用 `start()` 明确报错（或严格定义幂等，需与状态错误语义一致且有测试覆盖——优先明确禁止重复启动或已关闭后重启）；
  - 未启动或已关闭状态下调用注册、创建、驱动、控制、查询或 `watch` 均抛出明确的 `HostStateError`；
  - `close()` 必须幂等：进入关闭流程后立即拒绝新的注册、创建、驱动与控制操作；
  - 关闭时对所有**当前存在活跃驱动 Task** 的 Invocation 发起 Core `invocation.cancel()` 并等待其抵达终态，确保运行中的 Operator 任务完整清理；
  - 关闭时对处于 `paused` 或 `suspended` 且**当前无活跃驱动**的 Invocation **不强行调用 `cancel()`**；
  - 全部活跃驱动收尾完成后，清空驻留表并释放对 Invocation、Drive Task 及默认 `bindings` 的引用。
- **全异步公开边界（HD-011）**：
  - 所有注册、创建、驱动、等待、控制（含 `respond`）与查询接口均为 `async def`；
  - 仅构造、只读属性与 `watch(invocation_id)`（同步返回 `AsyncIterator[InvocationResult]`，与 Core `Invocation.watch()` 一致）为同步入口。

## 3. Workflow 注册与静态查询集成

- 提供 `async def register(workflow)`：接受 Core `Workflow` 或 `WorkflowIR`，委托内部 `WorkflowRegistry` 编译并登记，返回共享的 `WorkflowIR`。
- 沿用 Phase 1 全部注册规则：`(workflow_id, version)` 唯一、多版本共存、重复注册报错、编译失败不留半注册条目、无覆盖替换与注销。
- 支持运行期间通过 `await host.register(...)` 动态注册新工作流。
- 静态描述查询（摘要、图结构、节点/边/分组定义、入口输入 Schema）继续通过 `host.registry` 及既有静态投影函数同源提供，不在本阶段重复包装大量同义方法。

## 4. Invocation 创建与 Runtime Bindings（Core DEC-042）

- 提供 `async def create_invocation(workflow_id, *, version=None, invocation_id=None, input=UNSET, context=None, entry=None, bindings=None) -> str`（或等价简洁签名）：
  - **版本解析**：
    - 传入显式 `version` 时，从 `registry` 精确查找 `(workflow_id, version)`，不存在则抛出 `WorkflowNotFoundError`；
    - 省略 `version`（`None`）时，若该 `workflow_id` 在 `registry` 中仅注册了 1 个版本，自动选用该版本；若未注册抛出 `WorkflowNotFoundError`；若注册了多个版本则抛出明确的 `AmbiguousWorkflowVersionError`。
  - **身份与重名校验**：支持省略 `invocation_id`（交由 Core 或 Host 生成唯一 ID）或由调用方指定；若该 `invocation_id` 已在当前 Host 驻留表中存在，抛出 `InvocationAlreadyExistsError`。
  - **Bindings 合并**：若配置了 Host 全局默认 `bindings` 或传入了单次 `bindings`，按顶层键浅合并 `{**host_bindings, **call_bindings}`（同名键以单次调用为准）；业务值原样借用，不拷贝、不校验值内容、不介入外部对象清理。
  - **原生参数透传**：`input`（区分缺省 `UNSET` 与显式 `None`）、`context`、`entry` 原样透传给 Core `Invocation`，不在 Host 层增加 JSON 转换或额外业务类型限制。
  - **失败原子性**：若构造 Core `Invocation` 抛出异常（如非法入口、非法参数或非法 `bindings` 键），必须原子回滚，不得在驻留表中残留半成品记录。

## 5. 前后台驱动、等待与控制透传

- **单一内部 Drive Task 机制**：
  - 每个驻留 Invocation 至多关联一个活跃驱动槽位（受托管的 `asyncio.Task[InvocationResult]`）；
  - 清晰区分“活跃驱动结束”与“逻辑 Invocation 终态”：当驱动在 `paused` 或 `suspended` 稳定边界返回时，驱动 Task 正常完成并清零（`has_active_drive=False`），但逻辑 Invocation 仍保留在驻留表中处于非终态，后续可继续控制或恢复。
- **前台驱动**：
  - `async def run(invocation_id) -> InvocationResult`：通过同一托管驱动机制向前推进至下一个稳定边界并返回 Core 原生 `InvocationResult`；
  - `async def resume(invocation_id, responses) -> InvocationResult`：通过同一托管驱动机制原子提交响应并推进至下一个稳定边界并返回 `InvocationResult`。
- **统一后台驱动（启动与原子恢复合一）**：
  - `async def launch(invocation_id, *, responses=None) -> None`：
    - `responses is None` 时以 Core `invocation.run()` 在后台启动驱动；
    - `responses is not None` 时直接以 Core 原子 `invocation.resume(responses)` 在后台恢复驱动；
    - **快速失败**：启动入口在返回前须确认 Core 入口已合法接受本次驱动；若当前状态不合法（例如已终态、已有活跃驱动、或 `responses` 非法导致 Core 抛出控制/协议错误），必须立即在 `launch()` 调用处抛出原异常，不得静默吞进后台 Task；
    - 后台驱动结束后若出现未捕获的内核异常，须确保异常不被静默丢失（并在 `wait()` 时可观察，或记录清理而不触发未检索 Task 异常告警）。
- **等待语义**：
  - `async def wait(invocation_id) -> InvocationResult`：
    - 若目标任务存在活跃驱动，通过取消隔离机制（如 `asyncio.shield`）等待该驱动抵达下一稳定边界并返回其 `InvocationResult`；**取消外部 `wait()` 协程绝不能取消后台正在运行的 Invocation**；
    - 若目标任务当前无活跃驱动（包括 `created` 未启动、`paused`、`suspended` 或已终态），不死等，直接返回当前 `invocation.result` 快照。
- **控制透传**：
  - `async def pause(invocation_id) -> InvocationResult`：直接委托 Core `invocation.pause()`；
  - `async def cancel(invocation_id) -> InvocationResult`：直接委托 Core `invocation.cancel()`；
  - `async def respond(invocation_id, responses) -> None`：直接委托 Core `invocation.respond(responses)`（仅提交响应，不启动驱动）；
  - 所有非法状态转换、并发控制竞争与跨 Event Loop 误用均信任 Core Control Matrix 抛出 Core 原生异常，不复制状态机，不把 Core 合法语义改写为静默 no-op。
- **时间戳维护**：驱动启动/完成、控制到达边界或收到响应后及时刷新驻留条目的 `updated_at`（Unix epoch 微秒或明确一致的时间类型，与 Core 时间约定保持清晰统一）。

## 6. 查询、结果与实时状态观察

- **轻量摘要结构（`InvocationInfo`）**：
  - 使用冻结轻量 dataclass，仅包含：`invocation_id`、`workflow_id`、`workflow_version`、`status`、`has_active_drive`、`suspension_count`、`created_at`、`updated_at`；
  - 严禁在摘要中夹带 `outputs`、`context`、`errors` 或具体挂起载荷。
- **查询接口**：
  - `async def get_invocation(invocation_id) -> InvocationInfo`：不存在时抛出 `InvocationNotFoundError`；
  - `async def list_invocations(*, workflow_id=None, status=None) -> list[InvocationInfo]`：按注册/创建顺序返回匹配任务摘要列表；
  - `async def get_result(invocation_id) -> InvocationResult`：直接返回 Core 原生 `InvocationResult`（含 DEC-041 `context`、`outputs`、`errors` 与 `state`），不存在时抛出 `InvocationNotFoundError`；
  - `def watch(invocation_id) -> AsyncIterator[InvocationResult]`：校验 Host 状态与任务存在后透传 Core `invocation.watch()`。
- **Phase 2 终态驻留**：无 Storage 期间，进入终态的 Invocation（Core 已自动释放其内部 `RuntimeState` 与 `bindings`）继续保留在驻留表中供查询摘要与最终结果，直至 `host.close()` 统一清空。

## 7. 错误契约

在 `autoagent.host.errors` 中补充最小且清晰的 Host 异常（均继承自既有 `HostError`）：

- `HostStateError`：Host 未启动、已关闭或处于关闭流程中拒绝操作；
- `AmbiguousWorkflowVersionError`：省略 `version` 但对应 `workflow_id` 注册了多个版本；
- `InvocationAlreadyExistsError`：指定 `invocation_id` 已存在；
- `InvocationNotFoundError`：查找、驱动、控制或观察不存在的 `invocation_id`。

Core 自身抛出的异常（如 `InvocationControlError`、编译错误、协议错误）保持原样传播，不做宽泛包裹。

## 8. 非范围（本阶段严禁提前实现）

- Core `runtime_event_handler` / `user_event_handler` 接入、实时事件订阅、Event Buffer 或异步 Writer（归入 Phase 5）；
- `Codec`、`Storage` 契约（含任何空接口/临时抽象）、`MemoryStorage`、`DatabaseStorage`（归入 Phase 3 / 4）；
- `checkpoint()`、`unload()`、`load()` 及跨重启恢复（归入 Phase 3 / 4）；
- Workflow 历史 Metadata 持久化与跨重启结构冲突检查（归入 Phase 3 / 4）；
- 外部 JSON 输入解析、基于 Entry Schema 的运行期强制校验；
- 父子 Invocation 关系、Spawn/Await 编排协议、Session/Conversation、Server/CLI/UI 及对 `autoagent-agent` 的代码依赖。

## 9. 验收标准与工程门禁

实现须附带完整行为测试，覆盖以下核心场景：

1. **生命周期与关闭**：未启动/已关闭报错、`async with` 启停、初始 `workflows` 注册及失败回滚、`close()` 幂等、关闭时取消全部活跃驱动并等待抵达 `cancelled`、关闭时不强行取消 `paused`/`suspended` 非活跃任务、关闭后释放驻留引用。
2. **注册与版本解析**：单版本省略 `version` 自动解析、多版本省略 `version` 报 `AmbiguousWorkflowVersionError`、显式多版本并存执行、运行期动态 `register`、重复注册报错、Phase 1 独立 `WorkflowRegistry` 行为零退化。
3. **创建与 Bindings（DEC-042）**：自动/指定 `invocation_id`、重名报 `InvocationAlreadyExistsError`、全局默认 `bindings` 与单次调用覆盖浅合并、构造失败原子回滚、缺省 `UNSET` vs 显式 `None` 输入透传。
4. **前后台驱动、等待与控制**：前台 `run`/`resume`、多 Invocation 真并发后台 `launch`、暂停边界与挂起审批边界下 `has_active_drive` 正确复位但逻辑任务仍存活、`launch(id, responses=...)` 原子后台恢复、`launch` 在非法状态立即 fail-fast 报错、`wait()` 对无活跃驱动直接返回当前快照、**取消外部 `wait()` 协程不取消后台运行中的任务**、`pause`/`cancel`/`respond`/`resume` 全量遵从 Core Control Matrix。
5. **查询、Result Context（DEC-041）与 Watch**：`get_invocation`/`list_invocations` 过滤与轻量性验证、`get_result` 完整透传 `outputs`/`context`/`errors`/`state`、`watch` 实时观测状态与 Context 变化、终态后继续可查结果且驱动槽位已清零。
6. **工程门禁**：按根 `AGENTS.md` 执行 Host 隔离测试、Package 与 Workspace 全量测试、Lint、Format、Build 与 Diff 检查；产出 `packages/autoagent-host/docs/reports/REPORT-PHASE2.md` 记录改动、测试命令与实际结果；不修改 `autoagent-core` 或已确认设计文档，不得自行验收或合并 `main`。
