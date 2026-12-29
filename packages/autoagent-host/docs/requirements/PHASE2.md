# Phase 2 — 进程内 Host 运行时闭环

状态：2026-12-28 确认设计，2026-12-29 补充并发、观察和生命周期契约。待实施。
开发分支：`host`。
依据：[DESIGN §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[HD-011 与 HD-012](../DECISIONS.md)、根 `AGENTS.md`。

## 1. 目标与组织原则

在已验收的 Phase 1 `WorkflowRegistry` 基础上，实现纯进程内、可直接运行真实 Workflow 的最小 `Host` 运行时闭环，支持多 Workflow / 多版本托管、多 Invocation 并发前后台驱动、控制原语透传、Runtime Bindings 注入、轻量摘要/结果/Watch 观察以及优雅关闭。

组织原则：

- 保持接口与实现极简、直接，克制顶层导出；
- 复用已验收的 `WorkflowRegistry`（不破坏其独立同步用法及现有测试）；
- Host 管理自身 Event Loop、驱动和订阅，Invocation 的准入与状态转换由 Core Control Matrix 决定；
- 不提前构建空的 `Storage`、`Codec`、`EventPipeline` 占位抽象或冗余 DTO。

## 2. Host 构造、生命周期与全异步边界

- **构造**：`Host(workflows=(), *, registry=None, bindings=None)`（参数名可保持清晰简洁；不要求构造时已有运行中的 Event Loop）。
  - 若未传入 `registry`，内部创建新的 `WorkflowRegistry`；若传入外部 `registry`，直接使用该实例；
  - 可选 `bindings` 为 Host 级全局默认运行期依赖映射（按顶层 `str` 键校验并浅拷贝顶层容器，业务值原样借用，不深拷贝）。
- **只读属性**：提供 `registry` 只读访问及明确的生命周期状态指示（例如是否已启动、是否已关闭）。
- **启动与关闭**：
  - 提供 `async def start()`、`async def close()` 以及 `async with host:` 上下文管理协议；
  - `start()` 在当前运行的 asyncio Event Loop 上按顺序注册初始工作流。整批验证成功再发布，任一项失败则传播原异常，Host 不进入运行态，外部 Registry 的对象身份、既有 IR、条目及顺序均不变。无需通用事务或公开注销接口；
  - 成功启动后禁止重复启动和关闭后重启。仅运行中允许 Host 注册、创建、驱动、等待、控制、查询和新建观察。Host 自行校验这些入口、迭代取值及关闭操作所属的 Loop，状态或归属错误抛 `HostStateError`，不得先操作驻留表或启动 Task；
  - `close()` 幂等，并发关闭者等待同一次清理。进入关闭流程即拒绝新业务操作，通知存量 Watch 结束（§6），不得依赖消费者主动退出；
  - 对仍在驱动的 Invocation 通过 Core `cancel()` 请求取消，已在取消中的只等待收尾。逐一等待受托管驱动和 Operator 清理完成。若与自然完成、失败或停在稳定边界竞争，以 Core 实际结果为准，不重复取消或改写结果；
  - 无活跃驱动的 `created / paused / suspended` 不强制取消。清理完毕释放驻留表、驱动、观察、异常记录及默认 bindings 引用。外部 Registry 和借用资源仍由调用方管理。
- **全异步公开边界（HD-011）**：
  - 所有注册、创建、驱动、等待、控制（含 `respond`）与查询接口均为 `async def`；
  - 仅构造、只读属性与 `watch(invocation_id)`（同步返回 `AsyncIterator[InvocationResult]`，与 Core `Invocation.watch()` 一致）为同步入口。

## 3. Workflow 注册与静态查询集成

- 提供 `async def register(workflow)`：接受 Core `Workflow` 或 `WorkflowIR`，委托内部 `WorkflowRegistry` 编译并登记，返回共享的 `WorkflowIR`。
- 沿用 Phase 1 全部注册规则：`(workflow_id, version)` 唯一、多版本共存、重复注册报错、编译失败不留半注册条目、无覆盖替换与注销。
- 支持运行期间通过 `await host.register(...)` 动态注册新工作流。
- 静态描述查询沿用 `host.registry` 和已有投影函数。只读属性返回 Registry 本体，直接调用它的同步方法不经过 Host 生命周期检查。需要 Host 管理的动态注册使用 `await host.register(...)`。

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
- **驱动与控制**：下表所有方法均为异步，首个参数为 `invocation_id`。表中“已有驱动”指 Core 正在驱动该 Invocation。槽位用于跟踪工作，不能代替 Core 判断操作是否合法。

| 调用 | 无活跃驱动 | 已有驱动 |
| --- | --- | --- |
| `run(id) -> InvocationResult` | 委托 Core run，等待下一稳定边界 | 重复 run 由 Core 拒绝 |
| `launch(id, *, responses=None) -> None` | 后台 run，受理后返回 | 重复 run 由 Core 拒绝 |
| `resume(id, responses) -> InvocationResult` | Core 原子 resume 并等待边界 | Core resume 接受合法响应，等待原驱动边界 |
| `launch(id, *, responses=批次) -> None` | 后台原子 resume，受理后返回 | 通过 Core resume 原子提交，受理后返回，原驱动继续 |
| `respond(id, responses) -> None` | 仅提交响应 | 仅提交响应 |
| `pause(id) / cancel(id) -> InvocationResult` | 委托 Core | 委托 Core |
| `wait(id) -> InvocationResult` | 立即读取当前原生结果，异常见下文 | 等待调用时关联的驱动边界 |

- **运行中审批**：并行分支可能在整体仍为 `running` 时产生 Suspension。允许多个等待者和合法控制调用共享同一驱动。不得以活跃槽位拒绝 resume、覆盖原 Task 或提前清槽。提交响应与驱动切换的竞争由 Core 裁决，不把原子 resume 拆成 respond 加 run。只有 `None` 表示无响应，空映射也交 Core 校验。
- **启动受理**：`launch` 在 Core 已受理启动或响应后返回，无需等待工作完成。非法状态、无效或重复回复在调用处传播原异常。创建 Task 或固定次数的调度让步本身不能证明已受理。立即完成或返回失败结果均属已受理。启动竞争、受理失败和旧驱动收尾均不得留下空占位或清除后续驱动。
- **取消隔离**：外层 `run / resume / launch / wait` 被取消或超时，只结束调用者等待，已受理的驱动继续，已提交响应不回滚。调用者仍收到取消信号。显式停止使用 `cancel` 或关闭 Host。并发等待者互不影响。
- **异常可见性**：Host 必须检索托管 Task 异常。若驱动受理后 Core 向外抛出异常，等待该驱动的调用者及清槽后再次调用的 `wait` 均重新抛出该异常，直到下一次驱动受理或 Host 清理。准入错误仅返回给本次调用者。Core 正常返回的 `failed` 结果照常返回，`get_result` 始终读取 Core 结果。
- **时间戳维护**：驱动启动/完成、控制到达边界或收到响应后及时刷新驻留条目的 `updated_at`（Unix epoch 微秒或明确一致的时间类型，与 Core 时间约定保持清晰统一）。

## 6. 查询、结果与实时状态观察

- **轻量摘要结构（`InvocationInfo`）**：
  - 使用冻结轻量 dataclass，仅包含：`invocation_id`、`workflow_id`、`workflow_version`、`status`、`has_active_drive`、`suspension_count`、`created_at`、`updated_at`；
  - 严禁在摘要中夹带 `outputs`、`context`、`errors` 或具体挂起载荷。
- **查询接口**：
  - `async def get_invocation(invocation_id) -> InvocationInfo`：不存在时抛出 `InvocationNotFoundError`；
  - `async def list_invocations(*, workflow_id=None, status=None) -> list[InvocationInfo]`：按注册/创建顺序返回匹配任务摘要列表；
  - `async def get_result(invocation_id) -> InvocationResult`：直接返回 Core 原生 `InvocationResult`（含 DEC-041 `context`、`outputs`、`errors` 与 `state`），不存在时抛出 `InvocationNotFoundError`；
- **结果引用**：`get_result` 和无活跃驱动时正常返回的 `wait` 读取 `invocation.result`，非终态为 Live View。等待驱动完成时返回本次 Core 边界结果，保留 DEC-041 的 Context 顶层隔离与嵌套值共享语义。Host 不额外深拷贝或编码。
- **观察**：`def watch(invocation_id) -> AsyncIterator[InvocationResult]` 同步检查 Host 和目标，内容来自 Core watch，可合并变化。正常执行至终态时交付最终结果后结束。取消或关闭单个订阅只释放该观察，不影响其他观察者或驱动。
- **关闭中的观察**：Host 关闭时唤醒阻塞中的取值，存量迭代器（包括尚未首次取值的）正常结束，后续取值为 `StopAsyncIteration`。不伪造终态，不要求调用方先取消订阅；释放内部观察等待及引用，不取消消费者自身的业务 Task。
- **Phase 2 终态驻留**：无 Storage 期间，进入终态的 Invocation（Core 已自动释放其内部 `RuntimeState` 与 `bindings`）继续保留在驻留表中供查询摘要与最终结果，直至 `host.close()` 统一清空。

## 7. 错误契约

在 `autoagent.host.errors` 中补充最小且清晰的 Host 异常（均继承自既有 `HostError`）：

- `HostStateError`：Host 生命周期或 Host 所属 Event Loop 不符合操作要求；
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

1. **生命周期**：验证未启动、重复启动、关闭后重启及关闭中新操作的错误，验证上下文管理、并发关闭与重复关闭。关闭时覆盖活跃驱动取消、正在取消、自然完成竞争、Operator 清理及无驱动任务保留原状态。跨 Loop 覆盖注册、查询、驱动、Watch 和关闭，失败不得产生副作用。
2. **注册与版本解析**：单版本省略 `version` 自动解析、多版本省略 `version` 报 `AmbiguousWorkflowVersionError`、显式多版本并存执行、运行期动态 `register`、重复注册报错、Phase 1 独立 `WorkflowRegistry` 行为零退化。
3. **创建与 Bindings（DEC-042）**：自动/指定 `invocation_id`、重名报 `InvocationAlreadyExistsError`、全局默认 `bindings` 与单次调用覆盖浅合并、构造失败原子回滚、缺省 `UNSET` vs 显式 `None` 输入透传。
4. **驱动与受理**：多任务真并发、前后台到达暂停与挂起边界、驱动槽复位后可再次运行。用阻塞 Operator 验证并发两次启动只受理一次、启动返回即可 pause 或 cancel。覆盖立即完成、立即失败、终态重启、空批次和未知 Suspension ID。
5. **查询与观察**：验证摘要过滤、顺序及轻量性，验证结果完整性、Live View 与边界 Context、终态驻留。在 created、paused、suspended 上分别验证关闭前未取值和正阻塞的观察均能结束。验证单订阅取消不影响其他订阅及执行。
6. **并行审批**：让一个分支保持运行，另一分支等待审批。分别验证前台 resume 等待原边界、带回复的 launch 在释放阻塞分支前即可返回、respond 不另启驱动。重复提交同一回复仅一次生效，错误不影响原驱动。
7. **取消与异常**：受理后取消前台 run、resume 或一个 wait，其他等待者仍能拿到结果。用可控故障分别验证驱动中等待与清槽后等待的异常一致、正常失败结果不抛异常、无未检索 Task 异常警告。并发测试使用明确同步信号，超时只用于防止测试挂死。
8. **初始批次回滚**：外部 Registry 预存 A，初始批次先注册 B 再遇到重复或编译失败，断言调用方仍只看到原 A，IR 身份不变。
9. **工程门禁**：按根 `AGENTS.md` 执行 Host 隔离测试、Package 与 Workspace 全量测试、Lint、Format、Build 与 Diff 检查；产出 `packages/autoagent-host/docs/reports/REPORT-PHASE2.md` 记录改动、测试命令与实际结果；不修改 `autoagent-core` 或已确认设计文档，不得自行验收或合并 `main`。
