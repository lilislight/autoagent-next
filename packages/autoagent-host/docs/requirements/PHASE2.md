# Phase 2 — 进程内 Host 运行时闭环

状态：2026-12-29 按 HD-013 完成修订、实现和独立复验，负责人已确认[正式验收](../reviews/PHASE2-ACCEPTANCE.md)。开发分支 `host`。

依据：[DESIGN §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[HD-011 至 HD-013](../DECISIONS.md)、根 AGENTS.md。历史审查中要求 launch、后台原子恢复、受理检测及前台取消隔离的条款已被本版替代。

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
  - 关闭时阻止尚未开始的后台提交在关闭后启动。对于已运行的前台或后台驱动，沿用 Core cancel 并等待收尾，已在取消的只等待。不得取消调用方的业务 Task。无驱动的 created、paused、suspended 不强制取消。释放驻留表、Task、观察、后台异常、traceback 和默认 bindings 引用，保留调用方持有的外部 Registry。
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

## 5. 后台提交、等待与前台控制

### 5.1 公开接口

| 异步方法 | 行为 |
| --- | --- |
| `submit(invocation_id) -> None` | 仅提交一次 Core run 或复用未完成的后台 Task。无 responses 参数，不暴露 Task |
| `wait(invocation_id) -> InvocationResult` | 等待调用时取得的后台 Task，或按 §5.2 处理空闲情况 |
| `run(invocation_id) -> InvocationResult` | 直接 await Core run |
| `resume(invocation_id, responses) -> InvocationResult` | 直接 await Core 原子 resume，允许向已有驱动提交合法响应并等待边界 |
| `respond(invocation_id, responses) -> None` | 直接调用 Core 同步 respond，仅提交回复 |
| `pause(invocation_id) / cancel(invocation_id) -> InvocationResult` | 直接 await 对应 Core 操作 |

### 5.2 后台 Task 生命周期

1. Host 校验生命周期、Loop 和 ID。检查、创建及登记同一 ID 的后台 Task 之间不得出现让并发调用重复创建任务的空隙。提交返回只表示已登记或复用，允许 Task 尚未执行或已经立即完成。
2. 仅按后台 Task 判断去重。存在且 `not task.done()` 时直接返回 None，包括排队中、执行中、暂停或取消尚未收尾的情况。重复提交不会排队安排下一轮。没有 Task 或 Task 已结束（成功、异常、取消）时重新调度 `invocation.run()`。不得检查 Core 状态决定是否提交。
3. Host 检查与创建 Task 的错误直接传播。后台 run 的异常（含 InvocationControlError）在 wait 处原样传播，即使 Task 立即完成也保持该边界。正常返回的 failed 结果仍是结果。Task 自身取消与等待者取消须区分。
4. wait 捕获当前未完成 Task，通过 shield 或等价方式隔离等待者取消。多个等待者可共享同一次执行，后续提交不改变旧等待者的目标。无未完成 Task 时，若最近一次后台提交抛出异常则重抛，否则立即返回 `invocation.result`，包括从未提交及仅有前台执行时。wait 不等未来提交或整个 Invocation 终态。
5. 完成后及时检索异常、释放 Task 引用。保留后台异常及稳定的原始 traceback，重复 wait 不累积栈帧。成功登记下一次后台提交或关闭时清除旧错误。先处理已完成但回调尚未运行的 Task，防止旧回调覆盖新任务、错误或时间戳。
6. `has_active_drive` 仅反映是否有未完成后台 Task。排队时可能为 true 且 status 为 created，纯前台执行时可能为 false 且 status 为 running。关闭时不能仅凭此字段判断是否存在 Core 驱动。

### 5.3 控制与使用

- 前台 run、resume 不经 submit/wait，不创建额外的托管驱动或控制 Task，取消遵循 Core 原生行为。不得按后台 Task 拦截控制、把 run 偷换成 wait 或再次读取响应。非法参数、空批次、重复回复、状态竞争都由 Core 裁决。
- submit 后立即 pause、cancel 或前台 run 可能先于后台 run 到达 Core。保留实际顺序和 Core 的结果。需要确定已开始时，由调用方观察状态或业务信号。
- 运行中收到审批请求可直接 respond。挂起后可原子 resume 并等待边界，或先 respond 再 submit 后台继续，两次操作间允许其他控制介入。

```python
await host.submit(invocation_id)
result = await host.wait(invocation_id)
if result.state.status == "suspended":
    result = await host.resume(invocation_id, responses)
```

- **时间戳维护**：驱动启动/完成、控制到达边界或收到响应后及时刷新驻留条目的 `updated_at`（Unix epoch 微秒或明确一致的时间类型，与 Core 时间约定保持清晰统一）。

## 6. 查询、结果与实时状态观察

- **轻量摘要结构（`InvocationInfo`）**：
  - 使用冻结轻量 dataclass，仅包含：`invocation_id`、`workflow_id`、`workflow_version`、`status`、`has_active_drive`、`suspension_count`、`created_at`、`updated_at`；
  - 严禁在摘要中夹带 `outputs`、`context`、`errors` 或具体挂起载荷。
- **查询接口**：
  - `async def get_invocation(invocation_id) -> InvocationInfo`：不存在时抛出 `InvocationNotFoundError`；
  - `async def list_invocations(*, workflow_id=None, status=None) -> list[InvocationInfo]`：按注册/创建顺序返回匹配任务摘要列表；
  - `async def get_result(invocation_id) -> InvocationResult`：直接返回 Core 原生 `InvocationResult`（含 DEC-041 `context`、`outputs`、`errors` 与 `state`），不存在时抛出 `InvocationNotFoundError`；
- **结果引用**：`get_result` 和无未完成后台 Task时正常返回的 `wait` 读取 `invocation.result`，非终态为 Live View。等待驱动完成时返回本次 Core 边界结果，保留 DEC-041 的 Context 顶层隔离与嵌套值共享语义。Host 不额外深拷贝或编码。
- **观察**：`def watch(invocation_id) -> AsyncIterator[InvocationResult]` 同步检查 Host 和目标，内容来自 Core watch，可合并变化。正常执行至终态时交付最终结果后结束。取消或关闭单个订阅只释放该观察，不影响其他观察者或驱动。
- **关闭中的观察**：Host 关闭时唤醒阻塞中的取值，存量迭代器（包括尚未首次取值的）正常结束，后续取值为 `StopAsyncIteration`。不伪造终态，不要求调用方先取消订阅；释放内部观察等待及引用，不取消消费者自身的业务 Task。
- 显式 aclose 仅结束对应订阅。若正在执行 aclose 的调用方自身被取消，完成必要清理后传播外部 CancelledError，不能被内部取值取消的处理吞掉。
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

## 9. 必须清理的旧代码与测试

以 60adf8e 的 host.py 为基线，完成以下清理并在报告中逐项说明。禁止只改方法名称或保留两套实现。

- 移除 launch 公开入口、兼容别名及后台 responses 分支。删除 `_is_admitted`、`_wait_admitted` 及其内部 Watch、状态对比、回复二次遍历和调度探测。不得用 sleep、事件监听或手动推进协程替代。
- 删除 `_start_running_resume`、`_on_control_done`、`control_tasks` 以及仅为这些任务保留的关闭分支、回调和导入。保留用户主动调用的 watch。
- 将 `_start_drive`、`_await_drive`、`_settle_done_drive`、`_on_drive_done` 等收敛为最小后台提交与结算路径。删除前台包装、受理前后异常分类、重复状态读取与重复清槽。保留任务身份保护、异常检索、traceback 边界、时间戳、关闭协调。无行数目标，不为复用少量逻辑新增管理层。
- 迁移全部有效调用点及测试，删除仅验证废弃契约的断言并补等价新覆盖。保留历史报告。不要修改 Core 或引入后续阶段设施。

## 10. 验收标准与工程门禁

实现须附带完整行为测试，覆盖以下核心场景：

1. **生命周期**：验证未启动、重复启动、关闭后重启及关闭中新操作的错误，验证上下文管理、并发关闭与重复关闭。关闭时覆盖活跃驱动取消、正在取消、自然完成竞争、Operator 清理及无驱动任务保留原状态。跨 Loop 覆盖注册、查询、驱动、Watch 和关闭，失败不得产生副作用。
2. **注册与版本解析**：单版本省略 `version` 自动解析、多版本省略 `version` 报 `AmbiguousWorkflowVersionError`、显式多版本并存执行、运行期动态 `register`、重复注册报错、Phase 1 独立 `WorkflowRegistry` 行为零退化。
3. **创建与 Bindings（DEC-042）**：自动/指定 `invocation_id`、重名报 `InvocationAlreadyExistsError`、全局默认 `bindings` 与单次调用覆盖浅合并、构造失败原子回滚、缺省 `UNSET` vs 显式 `None` 输入透传。
4. **提交与竞争**：验证返回 None、不接受 responses、无 launch。用受控阻塞及执行计数验证同 ID 排队中和运行中重复提交只执行一次，不同 ID 并发。覆盖完成后回调未执行即重提、暂停后再提交、终态重新提交时 wait 收到 Core 错误、后台立即成功或失败、排队时关闭及纯前台执行时关闭。
5. **查询与观察**：验证摘要过滤、顺序及轻量性，验证结果完整性、Live View 与边界 Context、终态驻留。在 created、paused、suspended 上分别验证关闭前未取值和正阻塞的观察均能结束。验证单订阅取消不影响其他订阅及执行。
6. **前台与审批**：覆盖纯前台 run 下 wait 立即读取当前结果、前台取消遵循 Core、submit 后立即控制的真实顺序。并行分支阻塞时分别验证 respond 和 resume；重复审批、None 和空映射按 Core 处理，合法 Mapping 不被 Host 二次遍历。保留原子恢复与非原子两步用法的区别。
7. **取消与异常**：取消一个 wait 不影响后台或其他等待者。覆盖旧等待者与新提交交错、异常重复读取至少 100 次深度有界、异常重置、正常 failed 结果、无未检索异常。保留 Watch 回收和消费者取消回归，新增取消 aclose 调用方的测试。使用同步信号协调并发，避免依赖固定调度次数。
8. **初始批次回滚**：外部 Registry 预存 A，初始批次先注册 B 再遇到重复或编译失败，断言调用方仍只看到原 A，IR 身份不变。
9. **工程门禁**：按根 `AGENTS.md` 执行 Host 隔离测试、Package 与 Workspace 全量测试、Lint、Format、Build 与 Diff 检查；产出 `packages/autoagent-host/docs/reports/REPORT-PHASE2-SUBMIT.md` 记录旧逻辑删除清单、被替代的测试及新增覆盖、改动、测试命令与实际结果；不修改 `autoagent-core` 或已确认设计文档，不得自行验收或合并 `main`。
