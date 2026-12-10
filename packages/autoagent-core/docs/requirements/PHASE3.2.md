# Phase 3.2 — Invocation Interaction

## 1. 目标与边界

以已验收的 Phase 3.1 源码 `6de6b9aba882876ec1082cbc05834e4609f87150` 为功能和性能基线，在 core 分支完善单 Invocation 交互。遵守根目录 AGENTS.md、[DESIGN](../DESIGN.md) 和 [DECISIONS](../DECISIONS.md)（特别是 DEC-019–021）；本需求是已批准的增量契约。历史 Phase 3.1 需求中与本阶段冲突的条款由本阶段替代，其余仍有效。

目标是让外部既可在稳定边界逐轮运行，也可在并行执行中及时处理挂起，或先接受响应再决定何时运行。不需要每次回复都创建一个等待 Resume 完成的 Task。观察与执行独立。

不实现 Spawn/AwaitHandle/AwaitWorkflow/CheckStatus/Signal/Mailbox/Timer/Select、跨 Invocation 注册管理、父子关系和生命周期、Web Prototype、外部服务接口/依赖容器、Runtime Event/Trace、Checkpoint/Replay/Recovery/Fork/Load/Unload 或业务输出流。外部能力通过普通 Python 注入与调用组合，不进入 RuntimeAPI。未来恢复须考虑本阶段的逻辑进度，但本阶段不实现持久化。

## 2. 公开 API

```python
class Invocation:
    @property
    def result(self) -> InvocationResult: ...

    async def run(self) -> InvocationResult: ...
    async def pause(self) -> InvocationResult: ...
    async def cancel(self) -> InvocationResult: ...
    async def resume(
        self, responses: Mapping[SuspensionID, Any]
    ) -> InvocationResult: ...

    def respond(self, responses: Mapping[SuspensionID, Any]) -> None: ...
    def watch(self) -> AsyncIterator[InvocationResult]: ...
```

仅新增 respond、watch，扩展 run 的 suspended 准入；原有 API、Result 结构、业务值契约及其他行为保持。respond 是同步接受操作，成功返回 None；run/pause/cancel/resume 仍等待真实稳定边界并返回独立边界 Result。watch 只读且返回与 result 查询同语义的当前 Result，不是 drive，也不是稳定快照流。

同一 live Invocation 保留 owning event loop 和调用方 drive 所有权；外部在同一执行 loop 中使用控制和观察，watch 可在首次 run 前创建/开始迭代，不启动 drive 或转移执行所有权。不引入跨线程/loop 支持，不创建 Invocation 级 detached driver。

## 3. Control Matrix

| Status | run | pause | cancel | resume | respond |
| --- | --- | --- | --- | --- | --- |
| created | Accept | Reject | Accept | Reject | Reject |
| running | Reject | Accept | Accept | Accept | Accept |
| pausing | Reject | Reject | Override | Reject | Accept |
| paused | Accept | Reject | Accept | Accept | Accept |
| suspended | Accept | Accept | Accept | Accept | Accept |
| cancelling | Reject | Reject | Reject | Reject | Reject |
| completed / failed / cancelled | Reject | Reject | Reject | Reject | Reject |

Accept 仍须满足参数、所有权、合法目标和实际冲突约束；Reject 使用 InvocationControlError，不修改状态、不追加业务错误。Cancel 覆盖未结算 Pause 的规则不变。实际接受顺序决定竞态结果。result/watch 不属于改变生命周期的控制准入，所有状态均可观察。不得因已有业务错误而额外限制仍合法的操作。

## 4. Respond 与 Resume

### 4.1 共享的原子响应接受

- 使用非空 Suspension ID -> Response 映射；允许任意非空子集、分批回复，None 仅在契约允许时为合法值。无需全部解决才推进已回复的工作。
- 完整验证批次的所有权、ID、冲突、有效挂起、响应值契约与隔离后再提交；任何一项无效则整批拒绝。未知、重复或已消费/取消/失效的 ID 不可再次接受；无隐式 Merge、去重成功或部分接受。
- 提交时将已回复 ID 从公开 unresolved suspensions 和内部等待关系移除，保存其待消费 Continuation（原 Segment Output、Response、目标及必要进度），使其能够按普通调度获得执行资格。整个批次完成后才发布通知；不在接受操作内部执行 Handler，不为每个响应创建执行或等待 Task。
- 与 resume 复用同一响应接受语义与内部逻辑，原子性仅覆盖接受过程，不覆盖后续业务执行或外部副作用。不得因拆分而在 resume 接受与 drive 准入之间引入新竞态。

### 4.2 Respond 行为

| 状态 | 接受后的行为 |
| --- | --- |
| running | 保持 running，唤醒现有 drive，按普通准入消费 Continuation |
| pausing | 保持 pausing，保存待消费进度，不越过停止新 Segment 准入的边界 |
| paused | 保持 paused，不自动解除暂停或启动 drive |
| suspended | 保持 suspended，不自动启动 drive |

respond 在同步接受完成后返回，不等待 Operator、drive 或稳定结算。允许同一合法 Invocation 多次独立 respond。若接受发生在 running 后、Pause 接受前，是否已执行取决于实际准入顺序；Pause 已接受后不得为此开启新 Segment。已确认失败的工作仍受原 FailurePolicy 支配。

### 4.3 Resume 保留

resume 仍为原子接受 + 驱动/等待的组合操作：running 时唤醒并等待现有唯一 drive；paused/suspended 时启动唯一 drive（解除显式暂停），等待实际稳定边界。pausing 不允许 resume。原批次规则、控制等待者取消、native driver cancellation、内核缺陷传播均保留。不要为方便 Watch 删除 Resume、改为仅 ACK 或让 Core 自动托管 drive。

## 5. Run 与停驻语义

- 自然进入 suspended 的条件保持 Phase 3.1：无可推进的合法工作，存在未解决的合法 Suspension，不能掩盖真正 Stall。
- 进入稳定边界后，respond 可以改变内部进度而不改变生命周期。suspended/paused 即使已接受全部响应、公开挂起集合为空，仍保持原状态；待消费响应不等于正在执行。无需新增 ready 状态、公开待回复队列或 pending-response 查询 API。
- run 在 suspended 合法，包括没有已接受 Response 的情况。按正常 drive 和调度结算；若仍无可推进工作则自然再次返回 suspended，不报“无工作”错误，不重复 Entry、已有成功工作或已接受响应。不得将此实现为绕过正常控制与结算的特殊错误/虚假结果。
- paused 上 run 的既有解除暂停语义保持。所有执行仍由外部显式 drive；部分响应即可使对应 Continuation 推进，其他未回复工作仍保持等待。
- 真实终止、失败、Cancel、Pause 与自然挂起的优先级、资源清理以及已提交 Output/Error 语义不变。

## 6. Watch：只读最新状态通知

### 6.1 观察行为

watch() 返回独立的 AsyncIterator[InvocationResult]。首次迭代立即返回当前 result；后续公开信息发生有效提交时唤醒等待者并返回最新 result，没有变化时异步等待。允许合并多次变化，不保证逐条送达或观察到每个瞬时状态。不缓存中间 Result、通知历史、业务值副本，不提供回放、公开 revision、过滤、消息确认或外部 callback API。

返回 Result 复用现有查询语义：非终态为当前 live observation，终态为最终 Result。保留的旧 live view 可能随运行变化，不是通知时刻的历史快照；run/pause/cancel/resume 的稳定边界快照仍独立且不变。不得为了比较变化扫描全图、深拷贝或提前物化大值。

### 6.2 通知范围与提交位置

| 公开字段 | 应通知的有效变更 |
| --- | --- |
| state.status | 生命周期实际准入或稳定/终态结算 |
| state.suspensions | 合法挂起完整登记、整批 Response 接受后的移除、取消/失败清理导致的失效 |
| outputs | 结构出口结果的实际提交 |
| errors | 真实确认错误的实际提交 |

通知必须发生在相关内部逻辑进度与公开 Observation 一致之后，不暴露半提交批次或半登记 Suspension。一次逻辑提交可同时改变多个字段并合并唤醒。不需要为每次变化达到整个 Invocation 的稳定边界；并行 Node/Map 的单个 Unit 合法挂起必须在其他工作仍活跃时具备被观察的条件。实际交付受 event loop 协作调度限制，不承诺抢占同步 Handler。

拒绝的控制、未返回的 Suspension、未提交结果、可重试中间异常、普通内部 Node/Unit/Attempt/Stream Chunk/Context/路由/循环变化不通知，除非同时改变上述四类公开信息。不得以 status 不变为由遗漏挂起、出口或错误变化。无需人为制造额外通知或强制每次变化 yield/sleep。

### 6.3 生命周期与资源

- 多个 watch() 独立消费，互不阻塞、不抢占其他观察者的通知；查询与等待间不得丢失唤醒，慢消费者下一次迭代仍可获得最新变化。
- created、running、pausing、paused、suspended、cancelling 均可继续观察，稳定暂停/挂起不是 Watch 终点。完成、失败、取消后返回最终 Result 并结束；已终态开始迭代也返回最终 Result 一次后结束。内核缺陷仍由原 drive/control 异常路径传播，Watch 观察最终 failed，不把缺陷包装为业务 ErrorInfo。
- 停止迭代、关闭或取消观察者的等待不得影响 drive、已接受控制、其他观察者。清理自身等待资源，不保留已经结束/释放的观察者；不要求 Core 持有外部消费者任务。
- 发布通知不得执行外部业务代码或等待消费者，不因慢消费者产生背压、改变准入/Timeout/FailurePolicy、暂停运行或增加后台执行任务。没有消费者时不积累任何通知历史；观察者等待不计入执行资源或稳定边界判定。内部通知原语与版本表示由 Coding Agent 决定。
- Watch 与未来 Runtime Event、业务输出流完全独立，不以启用事件/日志为前提。外部可在观察结果后调用合法 Control API，业务处理、重复观察去重、传输与重连由外部负责。

## 7. 数据所有权、恢复基础及现有语义

- 已接受但未消费 Response 属于真实业务消费者需要的逻辑状态，不是通知缓存。保留与续体恢复所需的原 Attempt、Unit/Occurrence/Scope 关联、目标、前段 Output、Response、剩余预算及必要输入/Context；不要求另建 Response 存储结构。
- paused/suspended 即使所有挂起均已接受 Response，也不能丢失未消费工作。未来 Checkpoint 需区分等待响应与已接受响应，恢复时不重复接受、不重复 Entry。当前只要求内存逻辑状态正确，不新增 Checkpoint API/序列化格式。
- 保留原 ValueContract、外部值隔离、Retry 起点及 Attempt 累计 Timeout（接受/停驻等待不消耗执行预算）、Backoff、Stream、Map 有序结果与容量、循环和 FailurePolicy 语义；正常消费、替换、失败、取消及终态及时释放无消费者数据。
- 保留已有批量准备、统一准入与热路径优化。不要改变 Scheduler/Executor 的无关契约、增加历史记录或为通知引入全图检查。未使用 Watch/Respond 的执行成本应尽量保持基线。

## 8. 外部组合示例（说明能力，不规定 Web 架构）

普通稳定边界交互保持原有使用方式：

```python
result = await invocation.run()
while result.state.status == "suspended":
    responses = await handle(result.state.suspensions)
    result = await invocation.resume(responses)
```

分批回答并手动继续（已处于 suspended 或 paused，ID 合法）：

```python
invocation.respond({sid_a: answer_a})
invocation.respond({sid_b: answer_b})
result = await invocation.run()
```

并行工作中即时回答：外部单独持有 drive 与观察者，观察时读取当前未解决请求，对能够立即回答的请求调用 respond；无须创建每次回复的 Resume 等待 Task。若 drive 已停止，外部可选择保持停驻或再调用 run；若希望回复并立即驱动/等待，可直接用 resume。耗时业务处理及多控制者竞态由调用方正常协调。

Spawn/CheckStatus/SendSignal 可由普通 Operator 调用外部 Python 方法；Await/ReceiveSignal/Timer 等可由 Suspension + 外部匹配 + respond/resume/run 实现。提前到达的消息、消息认领、父子关系和生命周期由外部管理。用本地、确定性替身验证代表性组合即可，不实现外部管理框架。

## 9. 验证与验收

在保留现有有效行为测试的前提下，针对新增语义按功能补充测试；仅替换明确被新契约替代的旧断言。覆盖以下真实行为，不强制内部数据结构、Future/Event 实现或任意具体调度顺序：

- Control Matrix 新旧允许/拒绝/Override；respond 在 running、pausing、paused、suspended；原 resume 从 paused 解暂停、running 加入现有 drive；suspended 无回复 run 正常结算。
- 部分/全部/分批接受、None、非法混合批次原子拒绝、重复 ID、外部值隔离；接受后停驻再 run 的续体/预算/Attempt 进度正确；重复挂起、Map/普通 Node、Retry 及必要 Stream/Loop 组合。
- Pause/Cancel、FailurePolicy 与响应接受的竞态；已接受未消费工作在暂停保存、取消/失败失效时释放；不丢已提交成果，不改变原有异常传播和控制等待者取消语义。
- Watch 首次读取、四类公开变化、运行中单个并行分支/Map Unit 挂起及时可见且可 respond 推进（另一个活跃分支不先完成）；批量接受不会暴露部分提交；非法操作/内部变化无伪通知；查询与等待间变化不丢唤醒。
- 慢观察者合并、多个独立观察者、暂停/挂起继续等待、终态一次返回后结束、终态新订阅；观察者取消/关闭不影响 drive/其他观察者，异常退出/长时间观察资源及时释放，结果 live 与稳定快照隔离。
- 代表性外部组合（无 Watch 的原 Resume 循环、停驻分批回复后显式 Run、Watch + Respond 即时交互），无真实网络/外部服务依赖。包括 eager Task Factory 下受影响的准入与通知边界，避免回归。

最终交付执行相关针对性测试、全量 Core/workspace、隔离 Core、相关 lint/format、构建检查；遵循 AGENTS.md，非每次小修改都执行全量验证。记录实际通过数、环境、命令及未执行/基线问题。

同环境对比 Phase 3.1 验收基线和最终候选，使用既有核心矩阵及必要的代表性观察/响应负载，区分无观察者普通执行、并行挂起、观察与慢消费者、停驻响应的资源驻存。多次测量，归档原始数据，报告实际收益/回退/局限，不用任意硬阈值替代语义正确性，不为微小收益引入复杂实现。新正式测量存放 `benchmarks/phase3.2-invocation-interaction/`；不覆盖历史。证明未积累历史通知，未消费响应保留且消费/取消后无不必要驻存。

完成后提交中文 `docs/reports/REPORT-PHASE3.2.md`，包含实际实现、测试、性能与驻存结果、取舍和剩余问题。Coding Agent 不修改 DESIGN/DECISIONS/ROADMAP/requirements/reviews 或验收状态；如发现真实未决语义，报告具体场景、影响和候选方案，不能擅自增加限制。停止扩大范围，交由 Review Agent 审查并由负责人验收。
