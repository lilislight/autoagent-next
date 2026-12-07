# Phase 4.2 — Runtime Event

## 1. 目标与范围

以已验收的 Phase 4.1 源码 `4c84005eab623511b5075eff570bf9a7f03b8292`（验收文档 `f9f910c`）为基线，在直接执行的 Core 上实现可选 Runtime Event 及同步 RuntimeEventSink。遵守根目录 AGENTS.md、DESIGN、DEC-022/023。

Runtime Event 是执行日志，不是 RuntimeState 的镜像、State Operation、执行提交协议或 Recovery 的前置条件。尽可能用少量记录表达有价值的实际执行事实；UI 可基于 Workflow 定义与日志自行投影、推断，不要求每个内部状态与 UI 状态一一对应。Basic 应足以展示整体执行路径、已实际执行的 Node、关键失败及外部等待；不承诺还原全部调度内部状态，也不承诺丢失 Event 后仍能精确重建视图。

本阶段仅实现 Runtime Event、Sink 接口、采集和交付。不实现 User Event、Checkpoint、Replay、Recovery、Fork、Load/Unload、持久化层、外部日志服务、Trace UI 或新的执行控制。既有 Phase 1–4.1 功能与语义继续有效。具体模块划分、数据类、辅助函数、性能优化由实现方决定；下文是逻辑契约，不是强制的内部类图。

## 2. 启用方式、级别与交付

| 模式 | 记录范围 |
| --- | --- |
| 不设置 Sink（Off） | 不记录；不属于记录 Level |
| basic | Invocation、Node、Routing、真实 Edge/Scheduler 错误、挂起与响应；必要的身份及外层时间 |
| standard | Basic 全部事实，增加实际 OperatorCall、自定义 Hook 与内部时间统计 |
| full | 与 Standard 相同的 Event 类型、数量及逻辑时机，增加业务 Data |

Level 由 Sink 提供，Invocation 创建时确定本次采集级别。Invocation 仅增加可选 Sink 参数，现有构造方式保持兼容。允许多个 Invocation 共用 Sink；序号、时间与统计归属仍是各自 Invocation。共享 Sink 的跨线程/loop 安全、持久化、容量管理由 Sink 实现负责，不新增 Core 全局锁、registry 或后台任务。

公开接口的建议形态（具体命名和类型组织可按仓库习惯实现）：

```python
RuntimeEventLevel = Literal["basic", "standard", "full"]

class RuntimeEventSink(Protocol):
    @property
    def level(self) -> RuntimeEventLevel: ...

    def append(self, event: RuntimeEvent) -> None: ...

invocation = Invocation(workflow, input=value, event_sink=sink)
```

- 在采集前判断是否启用和所需 Level，不先构造、复制、计时再过滤。Off 不增加日志专用时钟读取、序号递增、Event 对象、业务快照或历史状态；保留原本执行所需的时钟与状态。Basic 不为普通 Map Unit 预建 Standard/Full 日志对象。
- 每个 Event 在相应事实成立时生成，立即同步调用 Sink；不等待 Node/Invocation 结束批量交付，不增加 await/yield、Task、异步 worker 或新的控制边界。Routing、整批 Response 是原有逻辑操作的一条 Event，不是事后缓冲多条 Event。顺序指实际生成及交付顺序，不要求外部持久化顺序。
- Sink 普通 append 异常由 Core 隔离，使用独立 Python Logger 尽力报告，丢弃本条，继续业务执行及后续 Event 交付。不 retry、不自动禁用、不回滚、不生成递归 Runtime Event，不将 Sink 失败作为业务 ErrorInfo。报告 Sink 错误本身失败也不改变业务结果。不要扩大捕获范围掩盖 Core 缺陷、native cancellation 或其他 BaseException 控制信号。
- Sink 可以同步阻塞调用方；外部可自行缓冲、批量写入、异步处理、限流或选择自己的失败处理。Core 不承诺无阻塞、无损、ACK、flush、close、重试、恢复交付或持久化一致性，不持有待发送 Event 队列。

## 3. Event 逻辑结构

```text
RuntimeEvent
    invocation_id
    sequence
    event_type
    timestamp
    timing
    payload
    data
```

- invocation_id 使用已有 Invocation 身份；sequence 为 Invocation 内单调递增的 Event 序号，按实际生成顺序分配（Sink 失败可能留下间隙）。不增加独立 Event UUID 或 Call ID；持久化层可另行生成自己的主键。
- event_type 表达具体事实。Invocation 生命周期分别使用独立类型，不使用统一 StatusChanged。timestamp 为统一的绝对时间戳类型，记录事实发生时间，而非 Sink 落库时间；明确所选单位与公开表示，建议微秒级 Unix 时间戳。
- timing 独立承载时间统计，不将时间指标混入 payload。payload 是各级别均可具有的非业务语义信息，包括执行身份、选择结果、错误、计数等，不等同于 Full 数据。
- data 仅 Full 采集，直接承载 Event 对应的业务对象；不统一包装为 input/output 对。多业务对象的少量场景可使用组合值。区分无 Data 和 Data 为业务 None；Basic/Standard 不采集 Data。
- Event 及其内容应具有稳定、不可变或等价的隔离语义；允许共享 Core 已有安全不可变值。不得暴露可修改 Runtime 的共享身份，也不强制在 Core 中 JSON 序列化、反复物化或复制整个 RuntimeState。Sink 可保留自己的 Event 和数据引用，Core 不因此延长业务值原本的消费者寿命；交付结束释放日志专用临时引用。不得保留原始 traceback 或整个异常对象作为长期日志数据。

### 3.1 身份

Node 通过 node_id 与完整 ExecutionScope（包含 Loop Region 与 iteration）定位。OperatorCall 通过 Node Occurrence、unit_index、attempt、segment_index 定位，并标记实际 Handler（Entry 或命名 Continuation）。普通 Node 只有一个 Unit；Retry 开启新 Attempt，Continuation 延续原 Attempt，Segment 序号在各 Attempt 内区分真实调用。不得为追踪强制分配所有 Unit 或改变现有 int 快路径、Retry、Suspension 记录结构。只为启用的记录保留必要、受实际在途工作约束的元数据，工作结束后清理。

Incoming 记录实际激活的 Edge ID 与来源 Occurrence，而非上游业务数据。Loop/嵌套/共享 Header 使用实际 Scope，不用单一 Node ID 混淆多轮。无需新增独立 Loop 生命周期 Event。

## 4. Timing 契约

Timing 仅包含以下五类可选时间指标（ns），按实际适用情况填写；组合操作可在 timing 中按 Edge ID 等语义身份关联同类指标，不新增其他计时类型或将计时塞入 payload。

| 字段 | 语义 |
| --- | --- |
| elapsed_ns | 对象起点至当前终点的真实经过时间 |
| execution_ns | 实际操作的执行耗时；例如一个 Segment、Hook、Condition 或路由结算 |
| queue_ns | 工作满足相应准入条件后等待实际执行的时间 |
| event_overhead_ns | 日志专用采集、构造、同步 Sink 交付等实际开销 |
| backoff_ns | 实际安排的 Retry 计划等待时长，不是实际停驻耗时 |

- elapsed/execution/queue/overhead 使用单调时钟；timestamp 使用绝对时钟。Invocation elapsed 从成功创建至终态；Node elapsed 从实际开始至自身终态（含其等待、暂停、Retry 等，不含 Node 完成后的 Routing）；OperatorCall execution 针对一次真实 Segment（包括合法 Stream 消费与相应处理），不包含前后挂起或 Retry 等待。
- 尽量围绕实际操作计时，避免把该操作外侧的日志采集和交付算作操作本身。保留真实经过时间；不使用虚拟时钟、不全局减去日志开销、不修改 Timeout/Retry deadline 或既有 budget 计算。异步工作可能受到其他同步 Sink 阻塞，实际耗时和 Timeout 也可能因此变化；不承诺计时或物理调度结果与 Off 完全相同。
- Standard/Full 记录有意义的 Node 和 OperatorCall queue 时间。Node 从实际 Ready 至开始；初次 Map Unit 可共享输入准备完成/可准入的起点，Retry 从计划可执行时间、Continuation 从响应接受并成为待执行工作时起，按既有准入语义计量。避免每个尚未执行 Map Unit 预分配记录；无法准确取得某项时间时不伪造，不为实现计时改变执行。Basic 不采集普通 Unit 级等待；外层 elapsed 与 overhead 保留。创建等待、暂停停驻、挂起等待、Drive 区间等可由已有 Event 推导，不增加专用字段或重复 Event。
- Node overhead 统计归属于该 Node 且在其终态记录前已发生的日志开销；Invocation overhead 统计该 Invocation 至当前记录构造边界已发生的日志开销，包括 Routing 等。并行 Node 不重复归因其他 Node 的 Sink 开销；不尝试扣除间接事件循环阻塞。当前记录自身尚未完成的交付开销不计入自己的统计，不增设补偿 Event；失败交付的实际开销也可计入后续汇总。不要为了精确分摊引入复杂状态或改变时间语义。

## 5. Event 清单及记录边界

Basic 17 种，Standard/Full 24 种。下表只列 Event 特有的非业务 payload、适用 Timing 与主要语义边界；公共字段不重复。无适用信息可省略，Error 使用现有真实错误语义（中间尝试错误是日志，不是新增 InvocationResult.errors）。

### 5.1 Invocation（Basic，8 种）

| Event Type | Payload | Timing | 记录时机 |
| --- | --- | --- | --- |
| InvocationCreated | workflow_id、entry_node_id | — | 构造、编译和输入/Context 校验成功后 |
| InvocationStarted | — | — | 首次实际进入 running，执行入口工作之前 |
| InvocationResumed | previous_status | — | 从 paused/suspended 再次进入 running |
| InvocationPaused | — | — | 实际到达稳定 paused |
| InvocationSuspended | — | — | 实际到达稳定 suspended |
| InvocationCompleted | — | elapsed、overhead | 成功终态完成结算 |
| InvocationFailed | errors（及真实已知终止错误） | elapsed、overhead | 失败终态完成结算 |
| InvocationCancelled | 已知原因（如有） | elapsed、overhead | 取消及必要清理完成 |

不记录 pausing/cancelling 或控制请求本身，不要求每次暂停、取消或恢复都经过某个固定的事件序列。run 从停驻继续与 resume 触发新 Drive 使用同一 Resumed 语义；running 中 resume 仅接受响应/等待现有 Drive 时不产生 Resumed。无响应的合法 run 仍按实际生命周期记录。拒绝的控制、Result 查询、Watch 订阅/通知/结束不产生 Event。缺陷与 native cancellation 沿用原传播路径，不把它们转换成可重试或伪业务错误；终态 Event 如实记录已有失败/取消事实。

### 5.2 Node（Basic，4 种）

| Event Type | Payload（均含 Node Occurrence） | Timing | 记录时机 |
| --- | --- | --- | --- |
| NodeStarted | 实际激活的 incoming（Edge 与来源身份） | queue（Standard/Full） | 实际开始，InputMapping/输入准备之前 |
| NodeCompleted | — | elapsed、overhead | 所有 Unit 完成、最终输出有效、Binding 成功提交后，Condition 之前 |
| NodeFailed | error | elapsed、overhead | Node 自身最终失败确认时，失败传播之前 |
| NodeCancelled | 已知原因（如有） | elapsed、overhead | 已开始未完成的 Node 被取消结算时 |

删除 Ready、Blocked、Skipped 等独立事件；未开始的 Node 不为日志产生取消记录。失败依赖产生的内部 failed Occurrence 不是实际 NodeFailed。NodeCompleted 之后的 Condition/Scheduler 失败不回退 Source Node，不重复记 NodeFailed/Cancelled。允许内部逻辑结算仍在同一同步路径内，不强制拆分物理步骤。

### 5.3 OperatorCall（Started/Completed/Failed/Cancelled 为 Standard；Suspended 为 Basic，共 5 种）

均包含 §3.1 的调用身份，不分别记录 Unit、Attempt、Segment 生命周期。

| Event Type | 额外 Payload | Timing | 记录时机 |
| --- | --- | --- | --- |
| OperatorCallStarted | — | queue | 实际开始一次 Entry/Continuation 调用前 |
| OperatorCallCompleted | Stream Chunk 数（适用时） | execution | 本 Segment 正常完成并形成有效 Unit Output |
| OperatorCallFailed | error、will_retry，Stream 统计（适用时） | execution、backoff（实际安排时） | 本 Segment 失败且 Retry 决策已知 |
| OperatorCallCancelled | 已知原因、可得的 Stream 统计（适用时） | execution | 已开始的实际调用被取消/放弃并结算 |
| OperatorCallSuspended | suspension_id、continuation_name，Stream 统计（适用时） | execution（Standard/Full） | Segment 产生有效 Suspension 且实际登记成功 |

- 每次实际调用记录真实结果，不为未准入的 Unit、未执行的 Retry 或尚未开始的 Continuation 生成 Call。Timeout 由既有错误/Retry 语义表达，不新增 Timeout Event。取消需覆盖显式取消、native cancellation、失败策略或 Map 同级失败造成的实际在途调用取消；不对已经成功、失败或挂起结算的 Call 再发取消终点。实际 Call 取消与 Node 最终 Failed/Cancelled 可以不同，不新增业务错误。
- OperatorCallSuspended 同时表达本次 Call 的结束与 Suspension 登记，不额外生成 OperatorCallCompleted 或 SuspensionRegistered。仅返回未使用的 Suspension descriptor、非法 Suspension 或未登记结果不能生成该 Event。Basic 虽不记录普通 Call，仍保留这个外部等待事实。
- Stream 归入 OperatorCall，不记录逐 Chunk/Reducer Event 或中间累积状态。Standard/Full 在实际可取得时提供本次调用的 Chunk 数等精简计数，执行耗时沿用 execution_ns；Full 记录最终有效结果。不要为 Basic/Off 遍历、计数或保留无业务需求的 Chunk；不改变 Stream close、Reducer、Timeout、Retry、契约或释放语义。

### 5.4 Hook（Standard，3 种）

| Event Type | Payload（均含 Node Occurrence） | Timing | 记录时机 |
| --- | --- | --- | --- |
| InputMapped | 成功/失败信息 | execution | 实际 InputMapping 执行结算 |
| Aggregated | 成功/失败信息 | execution | 实际自定义 Aggregation 执行结算 |
| OutputBound | 成功/失败信息 | execution | 实际 OutputBinding 成功提交或确认失败 |

同步 Hook 只记录一次结果，不记录 Started；失败使用同一类型附 error，不新增专用失败事件。未配置/未调用的 Hook 不生成 Event；默认 Map 聚合不记录 Aggregated。Hook 成功事实与后续数据契约失败分别如实表达，不把无效值当成已通过契约的结果，不改变错误分类。失败 Binding 的编辑不提交，不能记录为已提交修改。

### 5.5 Routing 与 Scheduler（Basic，3 种）

| Event Type | Payload | Timing | 记录时机 |
| --- | --- | --- | --- |
| RoutingResolved | Source Occurrence，实际 Edge 判断及实际路由提交信息 | execution（Standard/Full；各实际 Condition 时间可按 Edge ID 关联） | 一次真实出边评估/路由结算结束 |
| EdgeFailed | Source Occurrence、edge_id、error | execution（Standard/Full） | 真实 Condition 执行/契约失败确认时 |
| SchedulerFailed | error、实际可定位的 Node/Scope（如有） | 适用时 | 确认真实 Invocation 级调度错误 |

- 合并一次 Routing 的所有实际信息，不逐 Edge 生成 EdgeResolved 或 Condition Event。成功判断的 selected 只用 bool；无 Condition 默认选中，正常 False 未选中。真实失败由 EdgeFailed 即时记录；未评估/失败绝不伪装成 False，不增加 failed_dependency/cancelled 等公开 Edge 状态。
- RoutingResolved 区分实际评估结果与实际提交的路由/边界选择（需要时附 Source/Target Scope 等真实身份）；选中不代表后继已准入。Join、Loop Back/Exit 可能延迟实际激活或丢弃失败 Scope 的选择，不得提前声称后继执行或虚构 Target Scope。使用本次可见的真实结算事实与后续 NodeStarted.incoming 表达路径，不为完整 UI 额外保留历史或新增 Loop Event。
- 一次真实 Routing 的实际判断信息即使因 FailurePolicy 或 Scheduler 错误中止提交，也不能伪称成功提交；用同一 RoutingResolved 表达已经发生的判断和实际提交范围（可为空），而不是新增整套状态事件。未发生的 Routing 不制造空日志来补齐 Graph。正常无有意义出边/路由信息时不要求额外 Event。
- 保留 Phase 4.1 的三种 FailurePolicy、评估顺序、真实错误归属及 LoopControlError 终止规则；EdgeFailed 即使后续调度出错也不丢失。SchedulerFailed 只对应真实调度错误（例如 LoopControlError/WorkflowStalled）；WorkflowNoOutput 等 Invocation 自身错误由 InvocationFailed 表达。不记录派生 Skip/失败依赖、内部队列、引用计数、Scope 状态变化。不额外评估 Condition 或重跑 Scheduler 以补日志。
- Routing 的 Standard/Full 时间使用 execution_ns 及必要的 Edge ID -> 同类 timing 子对象；无实际 Condition 不伪造执行耗时。具体 payload 表示可由实现方确定，须能区分判断与提交，不建立额外的公开 Edge 生命周期模型。

### 5.6 Suspension（Basic，1 种）

| Event Type | Payload | Timing | 记录时机 |
| --- | --- | --- | --- |
| SuspensionResponded | 本次接受的 suspension IDs | — | 整批合法 Response 原子接受成功后 |

respond/resume 共用接受边界，一次成功批次只生成一条 Event，不按 ID 拆分。Full Data 与批内 ID 对应；无效批次、部分校验失败不产生已接受记录。接受与恢复执行独立，不能延迟到 Continuation 开始才记录。挂起登记由 OperatorCallSuspended 表达；不独立记录 Invalidated，UI 可结合实际 Node/Invocation 终态推断。不改变原子接受、响应校验、Watch 与调用方 Drive 语义。

## 6. Full 的业务 Data 归属

除以下对应事实外，Event 无额外 Data。数据直接表示业务对象，允许最小组合值；只记录已实际形成且能安全采集的结果，不重复运行用户代码，不为采集引入新业务值限制。

| Event Type | Data |
| --- | --- |
| InvocationCreated | 初始 Input 与 Context（组合对象） |
| InvocationCompleted / Failed / Cancelled | 已提交的公开 Outputs |
| NodeCompleted | 最终 Node Output |
| InputMapped | Mapping Output |
| OperatorCallStarted | 实际 Handler Input（Entry 输入，或 Continuation 实际参数） |
| OperatorCallCompleted | 有效 Operator/Unit Output |
| OperatorCallSuspended | Suspension Request 与中间 Output（组合对象） |
| SuspensionResponded | 本次已接受的 Response，按 suspension ID 对应 |
| Aggregated | 自定义 Aggregation Output |
| OutputBound | 本次实际成功提交的 Context 修改内容 |

NodeStarted 只记录 Incoming 身份，不重复保存 Incoming 业务数据；RoutingResolved、EdgeFailed、SchedulerFailed、OperatorCallFailed/Cancelled 不额外记录业务输入/Context。单次 Hook Event 只记录实际 Output/提交效果，而非完整 Hook Input。失败或不存在有效结果时不制造 Data；如业务结果为 None，仍可表达明确存在的 None。

OutputBound 不记录完整 Context；仅表达本次实际提交的修改（包括必要的删除表达），保持现有 Binding 事务及隔离语义。可复用现有安全编辑机制，具体修改表示由实现决定，不引入全局 State Operation、重放协议或为了记录而扫描复制完整 RuntimeState。失败 Binding 不保存为已提交修改。

接受不同真实执行边界之间必要的数据重复，不在 Core 引入 DataRef、跨 Event 去重索引或历史载荷；Sink 可自行去重、编码。Full 不延长 Core 原有中间数据持有周期，不将原始不可安全记录的异常对象或不合法业务值转成新的数据契约。

## 7. 实现与兼容性约束

- 记录位置应贴合实际语义边界，而非绑定当前函数名或内部实现结构。参考 Invocation 构造/_drive/_finish、_prepare_node、_run_slot/execute_segment、_suspend、_accept_responses、_complete_node/_node_failed、_settle_outgoing 及现有 Hook/清理路径。避免同一语义事实在多个层次重复发 Event；尤其注意并行 Map 取消、空 Map、eager Task Factory、共享 Header 和 Scope 提前退役。
- 保持现有公开 API、合法输入和组合方式、Control Matrix、Watch 四类通知、稳定 Result/live view、FailurePolicy、Retry/Timeout、Suspension、Context 事务、数据契约及消费者生命周期。日志不是新的执行准入条件或控制/恢复边界，不要求保存已完成 Occurrence；保持无 Sink 时的既有执行语义。
- 不新增为了日志便利的执行模式限制、业务拷贝、强制串行化、额外 Task、RuntimeState 全量快照或累计历史。使用必要的最小在途元数据；在工作结算、取消、关闭 Scope 和 Invocation 终态释放。
- 对未明确的内部实现选择保留 Coding Agent 自由度；遇到真实契约冲突或必须改变既有语义的情况，报告具体场景、原因和方案，等待设计确认，不擅自修改需求。

## 8. 测试与验收

在既有回归测试基础上增加针对性行为测试，不要求特定内部辅助类或函数拆分。

- **级别/结构/顺序：** Off 无日志专用采集；Basic 只含清单中的外层事件；Standard 包含内部事实且无 Data；Full 同类型、同事实和记录时机、具正确 Data（含 None/不存在区别）。验证 invocation-local sequence、共享 Sink、实际时间及交付顺序；拒绝控制、未执行 Hook、未执行 Node/Edge 不生成伪事件。
- **正常执行与错误：** 普通 DAG、Join、Map（含空 Map、默认及自定义 Aggregation）、Stream、Retry（成功/最终失败/Timeout）、输入/输出契约与 Hook 失败、OutputBinding 成功修改和失败回滚。验证 NodeCompleted 在 Condition 前，三种 FailurePolicy 下混合 Edge 成功/失败及未评估、未提交的真实区分，保留 Scheduler 错误、错误顺序及 Source Node 完成。覆盖共享 Header、嵌套 Loop 和 R1 已确认的混合失败顺序问题，不要求专用 Loop Event。
- **交互及取消：** 多次 Suspension/Continuation、批量 respond/resume、运行中接受、停驻后接受、非法批次、无响应 Run、Pause、Cancel、native cancellation、Map 同级失败取消、并行与 eager Task Factory。确认实际调用终点不重复、Suspended 不等同 Attempt 完成、响应接受只发一条、终态取消已开始工作且不产生派生业务错误。Watch 和 Control 行为不依赖 Event。
- **交付及所有权：** 每次事实成立即时同步交付，慢 Sink 阻塞及普通 Sink 异常隔离（包括连续失败、后续继续尝试），保留原有错误/取消传播；无 Core 积压。验证安全快照与业务隔离，Sink 保留引用与 Core 消费者释放独立。以大输出、Map 输入、Stream Chunk、Binding 修改、挂起/响应等代表性载荷检查正常与失败清理、终态及已关闭 Scope 的日志引用释放；不得为日志历史保留业务数据。
- **Timing：** 使用可控操作验证 elapsed/execution/queue/backoff、时间戳及 overhead 的边界、Retry/停驻排除于 Segment 执行、并行归属、当前终态 Event 自身交付不计入自己；不依赖不稳定的微秒级精确值。验证计时不改变原 Timeout/budget 规则，接受同步 Sink 对真实时间的影响。

执行 AGENTS.md 规定的 Core 全量、隔离 Core、workspace 测试、lint/format、build。正式性能对照采用 Phase 4.1 验收源码与本阶段候选源码，在同一环境、相同负载和可追溯参数下测量 Off / Basic / Standard / Full。至少覆盖普通同步/异步链、Join、Loop、大规模 Map（含足以观察 Event 数量差异的规模）、Stream、大业务数据；包括低开销 Sink 和代表性的慢/异常 Sink 场景，区分采集成本与 Sink 本身的成本。报告实际耗时分布、Event 数量、内存峰值/驻存、可比较的序列化体积或存储开销样例（由测试 Sink 测量，不强制 Core 持久化）。重点证明 Off 不产生无用工作、Basic 不随普通 Map Unit 数量线性产生日志、Standard/Full 不逐 Chunk 爆炸；有实际挂起等 Basic 事实时仍必须记录。保留有效回归，不为通过 Benchmark 禁用功能；不凭任意数字阈值改变设计。披露测量局限、未验证范围与实际开销，供负责人验收。

归档脚本及原始数据至 `benchmarks/phase4.2-runtime-event/`，新增中文 `docs/reports/REPORT-PHASE4.2.md`，说明实际实现/API、语义与需求对齐、测试、性能和驻存证据及任何偏差或未执行项。提交并 push 到 core 分支，交 Review Agent 审查；Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements/reviews，不自行验收、不启动后续 User Event 或 Recovery。
