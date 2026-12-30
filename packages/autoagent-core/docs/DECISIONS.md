# AutoAgent Core — 重要设计决策

## 维护方式

仅记录对架构、业务语义和长期约束有影响的选择；当前完整契约见 [DESIGN.md](DESIGN.md)，交付状态见 [ROADMAP.md](ROADMAP.md)。本文件不是第二份功能规格。新决策经负责人确认后追加；改变旧决策时保留历史并标记已替代，不覆盖历史背景。

本次为历史归档，依据可恢复的项目讨论、各阶段需求和历史报告。下列理由是对有依据的设计动机的概括，不是逐字会议记录；无法确认的动机不补写。没有将旧 V2 审查的建议自动视为新 Core 决策。具体内部实现算法不记录。

## DEC-001 — 重构为独立执行内核

**状态：已确认。**

背景：V2 在静态图执行、线程桥、System Command、持久化、恢复、事件、Host 管理等方面承担了大量职责，导致跨层耦合、重复路径、常驻成本及维护负担。

决策：在 autoagent-next monorepo 中独立建设 Core，先完成最基础可验证的单 Invocation 执行语义，再逐阶段增加控制、交互与恢复能力。Core 不是 Agent SDK 或 Host。

原因：降低底层复杂度与热路径固定成本，保证上层组合能力不反过来限定执行模型。没有采用继续把旧 V2 的 App、全图管理和完整持久化设施整体移植到新内核的方案。

依据：[旧路线图基线](https://github.com/lilislight/autoagent-next/blob/0cee21b3eed3ec9486a7b801ea1506b5f1f5f120/packages/autoagent-core/docs/ROADMAP.md)。

## DEC-002 — 静态 Workflow 与 Compiler / IR

**状态：已确认。**

决策：Workflow 是可编译的静态图，Compiler 验证并生成可复用的不可变 WorkflowIR；运行时处理动态业务数据和条件，而不动态改写图结构。

原因：让定义/执行分离，保留图的可理解性、静态拓扑与契约检查、复用及未来恢复的基础。支持 DAG、Route、Join 和合法可约 Loop，而不是只支持无环图或为实现简单禁止原已支持的循环组合。

后果：动态 Operator resolution、SubWorkflow 扩展或动态生成/注册新的 Workflow 可另行讨论；不属于当前改变运行中图结构的承诺。

依据：[Phase 1 基础报告](reports/REPORT.md)、[整合报告](reports/REPORT-CONSOLIDATION.md)。

## DEC-003 — 分离 Scheduler、Executor、Runtime 的责任

**状态：已确认。**

决策：Scheduler 负责依赖和合法图推进，Executor 负责实际执行与策略，Runtime 负责单 Invocation 的协调、控制与状态结算。RuntimeState 不应成为任意上层功能的存储容器。

原因：将图调度和外部执行区分开，使错误、取消、数据所有权及后续扩展可以在明确的责任边界处理。拒绝为了增加一个特性建立第二套平行执行语义或通用状态机框架。

依据：[Phase 1 报告](reports/REPORT.md)、[Phase 2 需求](requirements/PHASE2.md)。

## DEC-004 — Async-native 与统一执行路径

**状态：已确认。**

决策：调用者拥有 asyncio loop；同步 Operator 直接执行，异步 Operator await，Hook 同步，Stream 使用原生迭代。Core 不强制后台线程或默认线程池。早期专用 Inline executor 和 self-cancellation 兼容路径已被移除。

原因：避免让每次调用都承担跨线程、桥接与重复调度成本；保持策略、取消和异常处理的一致性。同步长时间阻塞的代价由真实执行模型明确承担，不宣称可以强制抢占。

依据：[整合报告](reports/REPORT-CONSOLIDATION.md)、[Phase 2 需求](requirements/PHASE2.md)。

## DEC-005 — 受控业务值与所有权，而非频繁序列化

**状态：历史决策；由 DEC-027 替代数据限制、复制与冻结策略；按需编码原则保留。**

决策：选择有限、可安全记录/恢复的业务值模型与显式 ValueContract；可信内部共享不可变快照，对 Handler/外部提供独立值；只有需要记录时才编码。

原因：兼顾数据隔离、Typed DTO 恢复和执行性能，避免正常执行反复 JSON 往返。Context 使用明确的 JSON 数据边界，不把任意 Python 实例/引用身份当作可恢复状态。

补充选择：StreamReducer 的中间状态直接在回调间传递，Chunk 和最终输出仍按契约处理；同契约直接边及 Map 可复用已验证快照。避免每次 reducer add 对不断增长状态进行完整复制或校验。

依据：[数据处理报告](reports/REPORT-DATA-PROCESSING.md)、[整合报告](reports/REPORT-CONSOLIDATION.md)。

## DEC-006 — Context 提交与路由分离

**状态：已确认；Node 完成与 Edge 失败归属由 DEC-022 补充；编辑机制由 DEC-028 替代，原子提交和路由分离保留。**

决策：OutputBinding 的编辑先局部保存，成功后发布；随后 Condition 读取已提交 Context。若 Condition 失败，不回滚已成功提交的 Binding。失败 Binding 自身的编辑不提交。

原因：保持明确的发布边界和真实业务行为，不为整个 Node 人为引入事务/回滚机制。过去关于将所有阶段视为单一原子 Commit 的讨论不直接转化为此处的设计；未来事件、持久化边界还需单独讨论。

依据：[Phase 1 报告](reports/REPORT.md)、[Phase 2 需求](requirements/PHASE2.md)。

## DEC-007 — 以实际消费者决定数据驻存

**状态：已确认。**

决策：内部只持有执行仍需的数据、依赖和进度；已消费上游输入、完成聚合的中间产物、关闭 Scope 等及时释放。历史与 trace 不通过完整 RuntimeState 无限累积。

原因：长期循环、并行 Map、大业务载荷与未来长时间等待都要求执行状态成本与当前工作相称，而非与历史执行总量一同增长。

后续澄清（Phase 3.1）：累计出口成果和确认错误属于 Invocation 产品，有外部消费者，不能作为无用中间数据回收。DEC-041 补充 Context 为默认公开产物。

依据：[数据处理报告](reports/REPORT-DATA-PROCESSING.md)、[Phase 3.1 需求 §11–12](requirements/PHASE3.1.md)。

## DEC-008 — 单 Invocation 是公开执行/控制单元

**状态：已确认（Phase 2）。**

背景：早期 Runtime.run 在单次调用内持有执行状态，不便于独立控制和后续恢复。

决策：公开独立 Invocation，稳定 ID，输入在构造时提供；调用方驱动。Core 不负责跨 Invocation 查找、线程或全局 submit。外部 Worker、Host 可组合多个独立 Invocation。

原因：将内核执行与运行管理解耦，降低全局共享状态及线程桥依赖，为单对象控制和未来跨环境调度建立清晰边界。

依据：[Phase 2 需求 §2–3](requirements/PHASE2.md)。

## DEC-009 — 严格控制准入与真实稳定边界

**状态：已确认；Phase 3.2 的 respond 接受边界及 suspended Run 准入按 DEC-019 补充。**

决策：Control Matrix 仅有 Accept、Reject、Override，非法操作明确拒绝；Cancel 可覆盖进行中的 Pause。控制完成返回真实边界，接受控制的 waiter 被取消不撤销已接受操作。Native drive cancellation 与显式 Cancel 共用清理语义，但保留 asyncio 的异常传播。

原因：明确控制与执行进度的实际顺序，避免隐式 No-op、重复执行或假完成；网络送达、去重和 ACK 恢复属于外部责任。

不采用：为了失败清理引入 failing/settling 生命周期或额外失败专用 Control Matrix。后续 Phase 3.1 增加 suspended 与 resume，但不改变这一原则。

依据：[Phase 2 需求 §4–8](requirements/PHASE2.md)、[Phase 3.1 需求 §7–9](requirements/PHASE3.1.md)。

## DEC-010 — Failure Policy 与 Control、业务错误与内核缺陷分离

**状态：已确认；Edge failure 的独立归属由 DEC-022 补充。**

决策：保留 fail_fast、continue_running_node、continue_running_branch。最终 Node failure 决定剩余合法工作，不改变控制矩阵；依赖派生错误、正常 Skip、取消与真实错误区分。LoopControlError 和真正 Stall 具有独立的 Invocation 级语义；Core 缺陷向调用者传播。

原因：允许用户选择需要的失败处理范围，同时不因记录了错误就人为限制合法控制或健康分支。保留已经确认的成果和错误，而非只保留第一条或将缺陷伪装为业务失败。

依据：[失败策略报告](reports/REPORT-FAILURE-POLICY.md)、[Phase 2 需求](requirements/PHASE2.md)。

## DEC-011 — Runtime API 取代专用 System Command 路径

**状态：已确认（Phase 3 方向）。**

决策：不沿用 V2 将 System Command 定义为一套特殊 Operator/Node 或独立内联 Command 执行引擎。普通 Operator 通过受限 RuntimeAPI 调用内核能力。

原因：避免重复的执行、策略、状态与调度实现；让普通 Operator 组合执行能力，而不要求为每个操作新建特殊 Node。RuntimeAPI 不与 Continuation 注册绑定。

边界：本阶段仅实现 Suspend 原语，不意味着 Spawn、Signal 等旧命令已被确认或必须进入 Core。

依据：[Phase 3.1 需求 §1–4](requirements/PHASE3.1.md)、[补充审查 S3](reviews/PHASE3.1-SEMANTICS-REVIEW.md)。

## DEC-012 — 显式返回 Suspension，使用已注册 Continuation

**状态：已确认（Phase 3.1）。**

背景：Operator 需要等待外部响应，同时支持未来完整卸载、重新加载并继续。

决策：Handler 显式返回 Suspension 控制结果，声明稳定命名的 Continuation；外部 Response 与上一 Segment Output 作为续体参数。挂起属于 Attempt 内部的执行边界。

原因：让逻辑状态脱离物理 Python 调用栈、活跃 Task、Future 与 Generator，不需要序列化 Closure 或重跑已经产生外部副作用的 Entry。保持普通 Python 函数返回与清理语义。

未采用：以特殊控制流异常挂起、保留 Coroutine 等待 Future、自动重新执行 Entry 模拟恢复、独立 Wait Node 或任意未注册续体。

依据：[Phase 3.1 需求 §2–5](requirements/PHASE3.1.md)。

## DEC-013 — 外部 Resume 合并响应接受与下一次 drive

**状态：Phase 3.1 已验收；其中不提供 response-only API 的限制由 DEC-019 替代，Resume 原有组合语义保留。**

决策：非空批次可满足部分挂起；原子验证和接受响应，然后在原 drive 推进或启动唯一 drive，等待实际稳定边界。不单独提供 response-only 操作。

原因：一个清晰的控制边界足以表达外部交互；避免将响应入库、状态转换和驱动职责拆成额外 API 并引入不必要的中间公开状态。原子性只覆盖接受，不是业务事务。

依据：[Phase 3.1 需求 §7–8](requirements/PHASE3.1.md)。

## DEC-014 — Pause 从 Node 边界升级为 Segment 边界

**状态：已确认；替代 Phase 2 的整 Node Pause。**

决策：Pause 停止新 Node、Unit、Attempt、Continuation 的准入，允许已执行 Segment 结算。合法挂起可停在 paused；显式暂停优先于自然悬挂。

原因：Map、Retry、外部等待等可能使整个 Node 长时间无法完成；更细粒度的安全边界可保留必要逻辑进度并释放临时执行资源，不必等所有外部响应。

不采用任意 Python 语句/Stream chunk 抢占，不强制通过取消活跃 Segment 获得暂停。

依据：[Phase 2 需求 §5](requirements/PHASE2.md)、[Phase 3.1 需求 §9](requirements/PHASE3.1.md)。

## DEC-015 — 区分 Attempt 执行预算、Backoff 与外部等待

**状态：已验收（Phase 3.1）。**

决策：Timeout 累计同一 Attempt 各实际执行 Segment 的经过时间（含普通 await）；Retry 开启新预算。外部挂起/暂停/调度等待不消耗执行预算。Backoff 是两次 Attempt 之间实际经过时间，暂停也算。

原因：Resume 不应重置执行时间，也不能因为用户等待一天而使业务计算预算被消耗。Backoff 本质是尝试之间的间隔，而非执行资源耗用。外部等待 deadline 由外部系统管理。

补充：实现采用本地单调时钟不属于当前 Backoff 缺陷，未来恢复须解决时钟域转换。Phase 3.1 验收采用 R1 的统一计时边界：普通最终 Output 与 Suspension Request/Segment Output 校验均在预算之外。R3/R7 的异常分类保留实际执行 deadline、非 Retry 的 Core 契约错误及内核缺陷/取消传播语义。完整契约见 DESIGN §6.5 和 §10；历史需求中的不对称计时条款由本次验收对齐替代。

依据：[Phase 3.1 需求 §10](requirements/PHASE3.1.md)、[综合审查 R1、R7 与 P2](reviews/PHASE3.1-REVIEW.md)。

## DEC-016 — 统一 Result 查询与稳定边界快照

**状态：已确认；替代 Phase 2 status-only 观测、空 paused result 与不保留终态 Result 的规则。Phase 3.2 由 DEC-020 补充 Watch，respond 不返回稳定边界 Result。**

决策：内部 RuntimeState、公开 InvocationState、InvocationStatus、InvocationResult 分工；只使用 invocation.result 查询，所有控制返回统一 Result。实时只读观测可以更新，稳定边界快照不随未来执行变化。

原因：状态、挂起请求、累计提交输出与错误需要作为统一外部观察，同时避免每次查询复制所有数据。终态对象与执行资源生命周期分离：保留最终产品，释放运行状态；不需要全局结果缓存。

依据：[Phase 3.1 需求 §6、§12](requirements/PHASE3.1.md)。

## DEC-017 — 设计语义保护，限制必须有已批准依据

**状态：已确认；属于整个 monorepo 的长期规则。**

决策：实现便利、性能、当前无使用场景、逻辑闭环或静态证明困难不构成新增限制的授权。保留合法但非常见行为，保留仍有效的行为测试，需求变化须明确批准。

具体例子：允许显式契约的长期重复挂起；不强制所有 Operator 正常终止；不因无 Continuation 禁用 RuntimeAPI；缺失注解不等于静态证明非法；不能为修复 Core 契约错误而禁止所有用户 ContractError 重试。

原因：内核的通用性来源于已定义的组合语义，修 Bug 或优化时不应反过来将合法行为判为错误。历史表述中的业务类型及所有权误用拦截由 DEC-027/029 更新；执行协议及安全边界仍须维护。

依据：[根目录 AGENTS.md](../../../AGENTS.md)、[语义保护审查](reviews/PHASE3.1-SEMANTICS-REVIEW.md)。

## DEC-018 — 分阶段扩展恢复能力，暂不承诺 V2 的具体机制

**状态：历史阶段方向已确认；Phase 3.2 交互范围由 DEC-019–021 确认，Phase 4.2 Runtime Event 由 DEC-023 确认，Phase 4.4 生产范围由 DEC-031–032 确认并验收；后续开发范围由 DEC-033 收敛。**

决策：先完成可靠、可安全停驻的内存执行模型；再设计跨 Invocation 交互与事件、Checkpoint、恢复、Fork、Load/Unload。Core 不直接管理存储及远程设施。动态 Resolver/Binding 与 SubWorkflow 后续独立讨论。

原因：避免为了未来需求提前保留全量历史、引入冗余状态表示或将旧机制不加判断移植进新 Core。未来逻辑状态可恢复，不能依赖进程内 Python Stack 或不兼容时钟域。

未决事项：父子绑定/外部调用和调度边界、Signal/Mailbox/Timer 是否有 Core 原语需要、Runtime Event 与 State Operation 的关系、事件粒度、恢复/Fork 的准确边界及持久化格式。旧 V2 决策并不自动成为新 Core 约束。

依据：[旧 Roadmap 基线](https://github.com/lilislight/autoagent-next/blob/0cee21b3eed3ec9486a7b801ea1506b5f1f5f120/packages/autoagent-core/docs/ROADMAP.md)、[Phase 3.1 需求 §14](requirements/PHASE3.1.md)。

## DEC-019 — 响应接受与执行驱动解耦，保留 Resume

**状态：已验收（Phase 3.2）；部分替代 DEC-013。**

决策：新增同步 respond，只原子接受合法响应，running 时唤醒已有 drive，pausing/paused/suspended 时不解除暂停或自行启动执行。保留 resume 的接受并驱动/等待语义，包括解除 paused；run 可从 suspended 驱动，包括没有新响应时按正常结算再次返回 suspended。仍只有调用方拥有 drive，不新增公开状态或后台 driver。

原因：允许观察者即时回复并行挂起而无需创建每次 Resume 的等待 Task；允许用户先分批回答再决定执行时机。接受与执行是不同的责任，自动执行仍可由外部组合。保留 Resume 的简单使用路径，避免迫使所有调用者改用多个操作。不采用 respond 自动启动后台 Task 或以无实际收益为由拒绝无响应的 Run。

后果：自然进入 suspended 的条件不变，但停驻后可能持有已接受未消费响应；该逻辑进度在稳定边界及未来 Checkpoint 中必须完整保留。严格批次校验、控制矩阵、异常传播与数据所有权仍适用。详见 DESIGN §8–9。

依据：[Phase 3.2 需求](requirements/PHASE3.2.md)。

## DEC-020 — Watch 是最新公开状态的只读通知，不是事件历史

**状态：已验收（Phase 3.2）。**

决策：watch 返回 AsyncIterator[InvocationResult]，通知四类公开信息的有效提交（DEC-041 补充 Context 为第五类）；初次读取当前值，允许合并，终态返回最终值并结束。观察与 drive 独立，不缓存历史、不等待消费者、不创建新的执行稳定边界，不依赖 Runtime Event。

原因：并行工作中单个 Unit 的 Suspension 可能在其他分支仍运行时需要立即处理；仅等待 run 返回稳定边界无法覆盖这一场景。统一 Result 通知也能反映回复、失效、部分成果与生命周期变化，无需为 Suspension 增加专用协议。采用异步迭代而非在执行路径调用外部 callback 或让消费者驱动生成器执行；不提供可重放流、公开 revision 或通知分类系统。

后果：外部读取最新状态并自行处理重复观察、消息传输和业务动作；不承诺每个中间状态都可见。保留现有 live Result 与稳定快照的区别。详见 DESIGN §12。

依据：[Phase 3.2 需求](requirements/PHASE3.2.md)。

## DEC-021 — 跨 Invocation 与外部服务由 Core 之外组合

**状态：已确认（Phase 3.2）；收敛 DEC-011、DEC-018 的后续范围。**

决策：不在 Core 实现 Spawn、AwaitHandle、AwaitWorkflow、CheckStatus、Signal、Mailbox、Timer、Select、父子生命周期管理。外部可通过普通 Python 依赖访问提供服务，用现有执行控制、Suspend/Continuation、respond/resume 和 watch 组合。Signal/Mailbox 在未来 Web Prototype 实现验证；不在本阶段定义外部系统形态，也不增加 RuntimeAPI 外部服务接口。

原因：Core 已具备独立执行、等待和恢复的基础；跨实例身份、消息匹配、定时、关系及生命周期属于外部协调责任。避免为外部服务在内核建立接口体系或重复 V2 System Command 路径。

后果：Core 只需证明组合能力充分；外部管理、网络、持久消息、重放、Checkpoint 和依赖重绑定的具体设计另行讨论。

依据：[Phase 3.2 需求](requirements/PHASE3.2.md)。

## DEC-022 — Node 完成与 Edge/调度结算语义分离

**状态：已验收（Phase 4.1，`4c84005`）；补充 DEC-006、DEC-010。出边整体失败的初版范围约束由负责人后续确认替代。**

决策：Node 在最终业务输出有效、OutputBinding（如有）成功提交后完成。Edge Condition 属于 Edge 而非 Node；其失败不撤销 Source Node 完成或已提交 Context，确认错误独立标识 Edge。后续 Scheduler 错误保持原 Invocation 级归属，不回退已完成 Node。逻辑边界分离不要求物理执行拆分、额外 Task、独立持久状态或新的控制边界。

原因：Node 负责业务计算及 Binding，Edge 负责路由，Scheduler 负责依赖与 Scope。当前实现把 Condition 的 ExecutionFailure 归入 Node failure，混淆了实际职责。未来 Runtime Event 应记录真实完成与失败事实，而不是新增 NodeOutputReady 等补偿事件以掩盖执行语义缺陷。

后果：保留既有三种 FailurePolicy 及 LoopControlError 终止行为，但按独立 Edge 失败应用策略。fail_fast/continue_running_node 在失败后停止剩余出边评估与新准入；continue_running_branch 继续评估其他出边，成功且依赖合法的同源分支继续，失败边按实际影响传播。原整组出边失败行为不再适用于 continue_running_branch。仍遵守 Join、Loop/Scope 及资源所有权规则，不要求逐边物理提交，不新增失败策略。实现不得依赖未来 Runtime Event 或 Recovery，不增加已完成工作历史驻存。

依据：[Phase 4.1 需求](requirements/PHASE4.1.md)；负责人确认的 Node/Edge 结算分离设计。后续确认：多出边部分成功、部分失败时，后继激活应遵循 FailurePolicy，而不是统一否决所有出边；替代初版保留整组路由失败的约束。

## DEC-023 — Runtime Event 是分级、即时交付的独立执行日志

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：已验收（Phase 4.2/4.2.1，`3cded05`）；收敛 DEC-018 的 Event 方向，补充 DEC-020/022。**

决策：在直接执行 Core 上增加可选同步 RuntimeEventSink，Level 为 Basic/Standard/Full，不配置即关闭。Basic 覆盖 Graph 实际运行事实及必要等待；Standard 补充实际调用、Hook 和内部计时；Full 仅补充业务 Data。统一公共身份、timestamp、Timing、非业务 Payload 与直接业务 Data；不增加 Event UUID 或 Call ID。合并 Routing 的实际判断和提交，不逐 Edge 记录正常结果；Call 身份表达 Unit/Attempt/Segment，合并挂起与 Call 终点，整批响应只记录一次；不记录 Ready/Blocked/Skip、独立 Loop/Watch、默认聚合或逐 Chunk。OutputBinding 只记录实际提交的修改。

原因：Runtime Event 服务于执行观察，不是每个 Runtime 内部状态的复制。参考 V2 的 OperatorCall、Routing 合并记录，避免 V2 的 Event/Delta 驱动、重复生命周期和全量状态驻存。保留 Basic 是为了大规模 Map 等高频工作可在不记录每个调用的情况下获得有用的 Workflow 视图；Standard 与 Full 区别为业务数据采集。同步即时交付减少 Core 缓存、ACK 和并发机制；Sink 普通失败不影响业务执行，外部自行管理存储及容量。真实计时与日志开销分别表达，不修改执行时钟语义。

后果：日志可能缺失，外部不得以此作为完整恢复记录；同步 Sink 可阻塞实际执行。核心执行、Watch、控制、失败及所有权语义保持不变。未启用时跳过专用采集，启用时仅保留必要在途信息；不为未来 Recovery 预建机制。后续 User Event/Recovery 独立设计。

依据：[Phase 4.2 需求](requirements/PHASE4.2.md) 及负责人逐项确认的记录级别、Event、Timing、Data、交付和所有权方案。

## DEC-024 — User Event 在 Node 上按阶段声明式映射

**状态：已确认并验收（含 Phase 4.3.1）；公开配置及 Sink 接口由 DEC-025 更新。**

决策：沿用 V2 Node UserEventMapper，按阶段分别绑定统一 Mapper 类型，增加 Call Output。Mapper 只获取当前结果与身份，不获取原始 Input 或完整 Invocation Context；不侵入 Operator/Reducer/其他 Hook，当时不设置 persist（此项由 DEC-043 更新）。

原因：Operator 可被不同 Node 复用，业务表达应独立于计算；Map 单 Call 输出可即时映射，无关高频 Chunk 不需要调用 Mapper；不为观察延长业务数据生命周期。

后果：独立可选 Sink，按真实结算边界映射，保留执行控制与数据所有权。同步 Mapper/Sink、阶段名称、公开结果结构及异常处理是本轮落地方案，详见 [Phase 4.3](requirements/PHASE4.3.md)，若有契约冲突先确认。

## DEC-025 — 统一 EventSink 与类型化 UserEvents 配置

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：已确认并验收（Phase 4.3.1）；替代 DEC-023/024 中双 Sink 公开接口和字典配置形态，不改变事件职责及采集语义。**

决策：Invocation 只注入一个可选 EventSink，提供独立 runtime_event_enabled、user_event_enabled 及两个同步 append 方法；仅 Runtime Event 启用时读取 runtime_level，Level 不含 None/off。提供可选 LoggingEventSink。Node 通过不可变 UserEvents 六字段配置 Mapper，不继续维护字符串字典或双 Sink 兼容接口。Context 仍只提供当前输出/结果及身份。

原因：统一外部交付入口，保留日志和业务消息的独立消费策略；具名配置字段支持 IDE 补全与静态检查，避免用户猜测字符串键。

后果：两类 Event 的 Recorder、序号、采集策略和异常隔离仍独立，无 Sink 或各自关闭时跳过采集。迁移旧 API 的测试与示例，保留所有合法业务执行和控制语义，不引入持久化或新的执行边界。详见 [Phase 4.3.1](requirements/PHASE4.3.1.md)。

## DEC-026 — 统一 Operator Segment 粒度的 Invocation 逻辑提交

**状态：历史原型决策（2026-12-09）；2026-12-11 起生产 Phase 4.4 范围由 DEC-031 替代。统一 Commit Point、运行中记录及增量方案暂缓；最小可恢复逻辑状态和 Segment 级执行进度原则保留。**

决策：Recovery、Checkpoint、Fork 使用同一组合法 Commit Point，最小业务执行粒度沿用 Pause/Suspension 的 Operator Segment；状态范围是整个 Invocation，而非当前完成的 Node。并行分支不需要全局停驻；未提交在途工作恢复为逻辑待执行工作，已提交事实不重复执行。只保存继续正确执行所需的状态及累计公开结果，能够无损重建的派生数据不保存。原子响应批次、真实结算及必要生命周期边界同样属于提交；普通同步 Hook/Prepare/Chunk 不强制各自产生提交。允许独立的必要结算提交，不改变已有执行顺序。

原因：复用现有执行与控制模型，避免多套恢复粒度、全局暂停或保存 Python 调用栈；同时保证大 Map 的已提交 Unit 进度及并行分支的真实逻辑进度可恢复。

后果：逻辑 Commit 与 Snapshot 频率、物理写入批次分离。Recovery 不依赖 Event 日志或全量历史，Core 不承担外部存储及跨 Invocation 管理；不承诺外部副作用 exactly-once。记录方式不预选，先用真实 Core 原型对照 Full Snapshot、State Operation、Hybrid；实验分支不直接合入 core，待报告、审查、负责人选择后再决定合并/移植范围。Timeout、Backoff、记录失败、版本及 Event 序号等细节仍待确认，不因原型假设而成为正式契约。

依据：[历史 DESIGN §12.4](https://github.com/lilislight/autoagent-next/blob/e258d21e9dcab59b0a739887627935ba439ac93c/packages/autoagent-core/docs/DESIGN.md#124-state--recovery已确认设计方向待原型验证)、[Phase 4.4.0](requirements/PHASE4.4.0.md)。

## DEC-027 — Native Data、语义只读与所有权转移

**状态：已验收（Phase 4.3.2–4.3.6，`e7389ed`）。**

决策：以原生 Python/Pydantic 对象为业务数据表示；Input、Hook 业务值、Result/Request/Event 语义只读。Operator/Continuation/映射/聚合输出、每次 yield、外部 Input/Response、Context 初始值和 Patch 新值等提交后转移所有权，用户不得修改原引用或共享可变子对象。Reducer 局部 State 可写。删除 Frozen 包装及普遍性防御复制；Retry 复用固定只读输入。保留 Core 自身需要的结构隔离、合法并发正确性、结果与事件时间点语义及消费者驱动释放。

原因：Core 是可信开发者 SDK。旧包装影响正常 Python/Pydantic 用法并带来转换成本。独立 Native Value 实验分支方案 C 方向已获认可；Review 核对原始数据 35/35 配置更快（降幅中位数 47.3%），但实验尚有契约回归与未覆盖场景，未独立重跑测试；仅为证据，不合并、不直接移植。新设计进一步改变所有权契约，应重新实现及验证。

## DEC-028 — Live Context 与显式原子 Patch

**状态：已验收（Phase 4.3.2–4.3.6，`e7389ed`）。**

决策：取消 per-Node/Attempt Context snapshot 及递归 COW；所有 Hook 读取 Live Context，语义只读。OutputBinding 返回顶层 Set/Delete Patch 或 None，由 Runtime 在完整验证 Patch 协议后同步原子提交。直接修改 Context 是用户 Bug；不允许为嵌套编辑自动复制。保持 DEC-022 的 Node/Edge 结算关系；Condition 失败不回滚已提交 Binding。Patch 可作为状态变化事实记录；Core 构造的稳定结构记录隔离其自身会修改的 live 顶层容器。开发者主动传递动态业务对象（含 Live Context 视图）的语义由 DEC-030 澄清。

原因：显式写意图兼顾原子性、简洁性和后续状态记录，不为任意原地修改建设编辑事务系统。频繁大列表追加的成本后续按真实需求评估，不预置 DSL。

## DEC-029 — 执行、类型元数据与序列化解耦

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：已验收（Phase 4.3.2–4.3.6，`e7389ed`）。**

决策：不限制 Runtime 业务类型，不重复或防御性校验用户数据，不检查上下游业务类型兼容性；保留单业务输入及双参数 Continuation、类型元数据及必要执行协议。移除 ValueContract 及执行层 Codec；UI Schema 外部按需生成；编码/解码归入 State & Recovery，缺少能力时明确失败，不提前禁止普通执行。原生任意对象能执行不等于承诺其可恢复或资源管理。

原因：数据描述、执行正确性和可序列化性是独立职责，避免 Core 重建 Python/Pydantic 类型系统。全局防御性审查须区分必要协议校验与只为用户误用的保护；未批准的执行语义变更报告 Owner，不擅自删除或新增。

交付：按 [Core Simplification](requirements/PHASE4.3.2-4.3.6.md) 重新实现，4.3.2、4.3.3 分别审查，负责人授权 4.3.4–4.3.6 连续开发、统一审查；最终完成修复及示例迁移。历史 Recovery 原型保持旧基线，正式 Recovery 从新数据模型继续。

## DEC-030 — Event 原生引用交付与 Sink 的时间点编码职责

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：负责人已确认，Core Simplification 验收对齐（2026-12-10）。**

决策：Runtime Event、User Event 和 Result 的普通业务值直接共享原生语义只读引用。开发者主动将 Live Context 视图、动态 Mapping 等作为业务值传递，保留其本来行为；Core 不负责冻结任意对象，也不保证深度历史快照。Core 自身必要的结构隔离和 Patch 原子性保持不变。需要持久化时间点内容的 Sink 在同步接收时先编码成稳定记录，然后缓冲或异步写入；只消费引用的 Sink 不被要求编码。编码能力、格式和失败处理不提前纳入普通执行层。

原因：避免为了历史记录重新建立已删除的业务复制、冻结及序列化体系；时间点记录由真正需要它的外部消费者负责。

依据：[最终修复审查 §2](reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md)、[综合报告](reports/REPORT-CORE-SIMPLIFICATION.md)；澄清 DEC-023、025、027、028，不改变已确认的 Event 采集与同步交付协议。

## DEC-031 — 显式稳定边界 Checkpoint 与 RuntimeState 驻存管理

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：负责人已确认并验收（2026-12-11，Phase 4.4，`de6b4dc`）。替代 DEC-026 的本阶段生产范围，不修改旧实验契约。**

决策：Phase 4.4 只实现外部主动的 checkpoint/unload/load。Checkpoint 仅在 created、paused、suspended 完整稳定边界生成，保存整个 Invocation 的最小可恢复逻辑状态并自动完成 JSON 编码。三种操作独立；Unload 释放全部 Core 运行状态，不等同销毁外部持有的 Invocation，不缓存 Checkpoint、不 Cancel；Load 恢复原身份、状态和进度，不自动 drive。终态不支持 Checkpoint，保留现有结果与自动清理。Workflow 兼容性仅采用开发者管理的 ID + Version，不引入 Revision、图指纹或迁移。保持 Event Sequence、Attempt/Segment 身份及计时语义，Backoff 跨卸载继续经过、Timeout 预算不消耗；不新增管理 Event。

原因：近期实际需求是主动保存及释放长时间停驻的 Invocation，而非每次执行状态记录或自动容灾。现有 Pause/Suspension 已提供稳定结算边界；先复用，避免为未来历史 Fork 承担持续采集、镜像及序列化开销。

后果：State Operation、StateCommitted、Commit Point/Sequence、Hybrid、运行中 Checkpoint、Replay/Fork 和自动故障恢复全部延后。旧 Recovery 原型作为独立历史证据保留，不合并或直接移植。存储、调用协调、重复加载和恢复策略由外部管理，不承诺 exactly-once。

依据：[DESIGN §12.4](DESIGN.md#124-serializationcheckpoint-与-loadunloadphase-44-已确认设计)、[Phase 4.4](requirements/PHASE4.4.md)。

## DEC-032 — Core 提供统一可扩展 JSON Codec

> 已由 DEC-038 完全替代；原决策保留为历史。

**状态：负责人已确认并验收（2026-12-11，Phase 4.4，`de6b4dc`）；延续 DEC-029、030 的执行与持久化分离。**

决策：Core 显式转换自身结构，提供零第三方依赖的统一 JSON Codec，内置常用可安全往返的 Python 类型；自定义对象通过显式 type_id 与 encode/decode 注册，不自动猜测对象类型、不动态导入。Checkpoint 创建时自动编码；Runtime Event、User Event 仍原生交付，由消费者按需调用同一 Codec。保留数据类型和缺失值语义，不能正确编解码时报错；默认不保证业务对象身份或共享引用、拒绝循环引用。JSON 格式版本不等同于 Workflow Revision。

原因：外部不应理解 Core 私有数据结构或重复实现 Event/Checkpoint 编码；同时不能将业务类型系统、编码成本和持久化策略重新引入普通执行。

后果：不增加 Runtime 类型限制，不要求所有 Event Sink 持久化，不修改现有同步交付与异常隔离。自定义类型的双向转换由开发者负责；不支持的普通业务值仍可执行。未来其他格式或增量记录按实际需求扩展。

依据：[Phase 4.4](requirements/PHASE4.4.md)。

## DEC-033 — 收敛 Core 后续开发范围，完成两项扩展后转入维护

**状态：历史规划决策（2026-12-11）；当前收尾范围由 DEC-034 进一步收敛，动态 Operator 延期。**

决策：Phase 4.4 已验收，当前 Core 最后一轮计划内功能开发仅保留动态 Operator Resolver/Binding 与编译期 SubWorkflow。前者由 Core 定义必要接口及执行集成，外部实现解析与选择策略，不引入 Capability、Provider、Registry 等应用层概念；后者服务定义层复用，Compiler 展开为同一 WorkflowIR 的普通 Node/Edge，不在 Runtime 创建独立 Invocation 或特殊执行类型。Spawn/Await Workflow 与跨 Invocation/Worker 协调仍由外部模块组合。

原因：现有 Core 已具备独立执行、控制、观测和稳定状态保存恢复的基础能力；动态执行选择需要与既有执行契约协作，静态 SubWorkflow 具有实际定义复用与易用性价值。优先完成这两个明确需求，而非继续为假想的历史恢复和基础设施需求建设通用抽象。

后果：State Operation、运行中 Checkpoint、Commit Point、Replay/Fork、自动故障恢复及节点级远程执行延期；原 Phase 4.5 不启动，4.6 不作为独立开发阶段，必要稳定性和组合验证并入 Phase 5 最终验收。两项功能分别确定详细需求，完成实现、审查和负责人验收后，暂时结束主动 Core 架构设计，转向其他模块开发；Core 继续接受基于真实缺陷与需求的修复和扩展。此决策不提前确认 Resolver 名称/签名、解析边界、绑定恢复格式、SubWorkflow 公开契约或展开细节，也不授权在详细需求确认前编码。

依据：[ROADMAP Phase 5](ROADMAP.md)、[DESIGN §14](DESIGN.md)；延续 DEC-021 的外部组合边界和 DEC-031–032 的显式恢复与序列化契约。

## DEC-034 — 暂缓动态 Operator，仅以编译期 SubWorkflow 完成 Core 收尾

**状态：负责人已确认（2026-12-11）；SubWorkflow 具体契约由 DEC-035 确认。**

决策：动态 Operator Resolver/Binding 移出当前开发里程碑，暂不提供相关 Core API。此前关于动态引用、解析粒度、失败反馈、绑定恢复等讨论均未形成已批准契约，不预建接口或内部结构。仅保留静态 SubWorkflow，原 Phase 5.2 简化为 Phase 5。普通 Operator 内部的业务选择不受影响。

原因：动态解析需处理 Attempt、Continuation、Retry/Timeout、失败反馈和跨进程绑定恢复等复杂契约；当前不优先支持此类高级能力，优先完成具有直接定义层复用价值的 SubWorkflow，尽快转入其他模块开发。

后果：SubWorkflow 仍为编译期展开，不引入独立 Invocation、专用 Runtime 状态或 Spawn/Await 语义。完成其详细设计、实现、审查和负责人验收后，Core 暂时进入维护阶段。其余延期能力及外部组合边界保持 DEC-033 的原则；只有实际需求明确时再评估动态 Operator。本决策不提前锁定 SubWorkflow 的接口、连接规则或编译算法。

依据：[ROADMAP Phase 5](ROADMAP.md)、[DESIGN §14](DESIGN.md)；部分替代 DEC-033 的计划内功能范围。

## DEC-035 — 继承 V2 的编译期 SubWorkflow 组合语义

**状态：负责人已确认并验收（2026-12-11，Phase 5）。实现基线 `1aaedb1`。**

决策：以 V2 固定提交 `a3e776207c0e676488ca5a00feb29d950860b45e` 的 [展开实现](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/compiler/expansion.py) 和测试为参考。SubWorkflow 直接引用 Workflow，按嵌入实例递归展开；单入口/出口自动选择，多候选显式选择；先按入口结构可达范围裁剪，再选择对外连接出口，保留其他可达出口。使用 `/` 路径形成唯一真实 Node/Edge ID，重写父边，普通编译器重新分析完整图。

原因：V2 已验证定义层组合、复用、嵌套和边界选择，不需要重新构造执行抽象。现有 Core 已移除全局历史输出访问及物理业务值包装，只需适配 InputMapping 的局部 Edge ID 和 Condition 的作者源 Node ID；真实运行/观测/恢复身份仍用展开 ID。

后果：SubWorkflow 不是新执行类型，不产生独立 Invocation、Context、Scope、Retry/Timeout/Map/Stream、Policy 或事件；共享外层 Context、FailurePolicy 与既有执行/恢复机制。嵌入入口遵守当前 incoming 和 invocation_input 契约，不迁移 V2 的数据查找、Capability、Pydantic、Registry 或 Revision。通过必要的编译、运行、恢复与性能测试后结束 Core 计划内功能开发。动态 Operator 继续延期，Spawn/Await 继续由外部实现。

依据：[DESIGN §4.3](DESIGN.md)、[Phase 5](requirements/PHASE5.md)；延续 DEC-034 的收尾边界。具体内部字段与算法由实现决定；遇到未明确的实际契约冲突提交负责人确认，不通过扩大功能或限制合法图来解决。

### Phase 5 验收补充

负责人在实现讨论中确定：若一个 Node 的结构入边作者局部 ID 存在重复，该 Node 的 incoming 在编译期统一确定为全局 Edge ID；其余 Node 仍使用局部 ID。该选择避免值覆盖及动态命名切换，不新增 RuntimeState 或公开 API。详见 [PHASE5 §4](requirements/PHASE5.md)。2026-12-11 负责人确认验收，Core 结束计划内功能开发，进入稳定维护；例子补充属于使用层工作。验收依据及端点回退的待明确边界见 [Phase 5 Review](reviews/PHASE5-REVIEW.md)。

## DEC-036 — 全模块正确性维护：FailurePolicy 优先与保留简单执行边界

**状态：负责人已确认并验收（2026-12-11），源码基线 `d4d6da8`。**

依据 [原始审查](reviews/CORE-FULL-MODULE-REVIEW.md) 与 [复现报告](reports/REPORT-CORE-FULL-MODULE-REPRODUCTION.md)（`1072988`，生产源码树 `8525090d5a7994060d4585c8ec86a4d31ae374a7`），修复 R1/R2/R3/R8/R9/R10b/R11/R14a/R14b/R15。R4 按已确认 FailurePolicy 和实际 Scope/依赖归属处理；不因 Header 失败新设策略，也不直接把所有 False 改为失败。具体存在争议的 continue_running_branch 图的 Join 结果须以现有契约核实，无法唯一确定时报告。R3 允许后续健康 Scope 合法再次进入兄弟循环，按策略与实际依赖准入，不复活同一已失败结算的下游逻辑实例、不永久封禁 Region。

R7 选择简单的现有同步即时事件交付：不为重入情况下 User Event 顺序引入队列/额外保证。R13 保留 Segment/Task 级 RuntimeAPI 可见性及流式禁止 Suspend 的规则，不增加逐 Chunk 权限切换。R5、R6、R10a/c、R12、R16 保持现状，不借缺陷修复引入无关优化或新约束。Examples 暂不补充。

原因：实际复现支持明确正确性维护，但不支持把所有静态推演和优化建议当成缺陷；应遵循已有策略、逻辑执行身份和 SDK 信任边界。

后果：Core 仍处于维护，不新增开发 Phase 或功能。必要状态仅按实际生命周期保留，若涉及恢复须同步保持 Checkpoint 正确性。按 [维护需求](requirements/CORE-CORRECTNESS-FIX.md) 实现、验证及 Review 后由负责人验收。

### 维护验收补充

负责人确认本轮验收并接受 Review 建议：R4 保持现有行为。continue_running_branch 下处于父 Scope 且实际已独立结算的共享 Header 直接边（含 False）保留正常结果；实际失败 Scope 所拥有的出口仍服从其失败结算。没有新增特殊 FailurePolicy 或按 Header 数量判断的规则。R3 复用 loop_failed_entries 的空集合记录已消费的失败入口，按真实父 Scope 生命周期释放；含该记录的新 Checkpoint 不支持旧 reader 降级，旧数据已经丢失的失败事实无法自动恢复，不承诺跨版本迁移。R14b 的原生层 TypeError 分类限制保留并披露。详见 [验收审查](reviews/CORE-CORRECTNESS-FIX-ACCEPTANCE.md)。本次验收不授权分支合并、不启动其他功能。

## DEC-037 — User Event 仅表达开发者自定义业务事件

> 其中 Codec、EventSink/LoggingEventSink 或 JSON Checkpoint 相关公开契约由 DEC-038 替代，其余语义继续有效。

**状态：已验收（负责人授权审查、验收及合并），源码基线 `518fed6`。**

决策：UserEventSpec 改为 type/data，最终 UserEvent 仅 invocation_id、sequence、timestamp、type、data。不自动附加执行来源字段，不新增 source/details 容器。保留完整 UserEventContext、六种 Mapper 触发、同步 EventSink、独立 Sequence、异常隔离及现有恢复语义。开发者按需将来源信息放入 data；RuntimeEvent 不变。统一 Core Codec 按需编码新事件。

原因：User Event 面向业务/UI，来源信息由应用协议决定；Runtime Event 已承担标准化执行观测。自动附加来源使业务事件契约和运行调试语义不必要耦合。简化不应损失 Mapper 获得真实执行身份的能力。

后果：局部破坏性公开字段变更，直接替换旧 kind/payload 与自动来源字段，不承诺旧 User Event JSON 迁移。保留现有执行语义与 Checkpoint 格式；不引入存储、异步事件或其他功能。部分替代 DEC-024/025 相关最终事件结构，其他决定保持有效。详见 [维护需求](requirements/USER-EVENT-SIMPLIFICATION.md)。

## DEC-038 — Core 原生数据边界与独立 Event Handler

状态：2026-12-13 负责人确认设计并最终验收，源码基线 `08b1f077ba384cc2bf8a87bf596bff8fe36a0929`。详见 [最终验收](reviews/CORE-EXTERNAL-INTERFACE-ACCEPTANCE.md)。

决策：Core 完全移除 Codec 及所有 JSON 编解码 API，不新增 to_record/from_record、Codec Protocol 或回调。Checkpoint 直接返回公开原生结构化数据，Core 负责自身私有结构转换、结构校验及恢复；Event 在构造时完成必要的私有结构转换，直接交付公开原生对象。业务值不编码、不深拷贝、不验证可序列化性。外部负责序列化、反序列化、持久化及延迟消费隔离。Checkpoint 保留独立结构版本与稳定边界，不增加运行中恢复机制。

决策：移除 EventSink 与 LoggingEventSink，Invocation 构造及恢复采用独立可选同步 runtime_event_handler、user_event_handler，runtime_event_level 独立配置（默认 standard）；缺省 Handler 即关闭对应采集。内置 log_runtime_event、log_user_event 函数保留现有结构化日志能力。保持 Event 语义、异常隔离、合法重入、独立序号与 Timing 连续性。外部自行实现分发、缓冲及存储。

原因：结构提取/恢复属于完整 Runtime，编解码和消费机制不是；两类 Event 的独立 Callable 已足够，不需要复合 Sink Protocol 或内核 EventBus。拒绝 Core 控制编解码回调，以及仅改名但保留序列化依赖的方案。

后果：直接替换旧 API，不保留兼容层或旧 JSON 迁移；历史报告、需求与验收事实保留，旧接口以新需求为准。Host 默认承担统一 Codec，但 Core 不依赖 Host。保留 Phase 4.4 稳定边界及其余执行、恢复和数据所有权语义。

依据：[DESIGN §12.2–12.4](DESIGN.md#122-runtime-event-与-event-handler)、[Core External Interface Simplification](requirements/CORE-EXTERNAL-INTERFACE.md)。

## DEC-039 — 跨平台实际时间与协作式定时

状态：2026-12-14 负责人确认最终验收。源码基线 `39592d1a81343cd89e3eaf6c136bd18272443a36`，生产源码树 `ce0bbb4cd11202c4ffc91ad71bb59602266cdf7b`；C1–C3、Retry/Checkpoint 计时及 Review R1 全部关闭。见 [最终验收](reviews/CORE-TIMING-CORRECTNESS-ACCEPTANCE.md)。

决策：Python 3.12+ 跨平台实际经过时间、Timeout/Retry 期限使用标准库高精度单调时钟，asyncio timer 仅用于等待、唤醒和协作取消；只有实际到期才允许 Core 发起超时取消或准入 Retry。保持原有时间预算、事件和恢复契约，允许真实零耗时，不引入 ClockProvider、平台专用时钟、定时器框架或抢占执行。Event 绝对时间戳和跨进程恢复仍使用墙钟；Checkpoint 公开结构不变。

原因：Windows CPython 3.12 GetTickCount64 粒度可导致短任务耗时为零、同步迟到结果被接受；asyncio timer 与 Stream deadline 检查也可能不一致，吞取消后执行 finish。统一实际期限判断既修复错误，也可减少混合时钟域转换。保留标准库取消管理，采用最小实现，不借机优化无关路径。

依据：[专项维护需求](requirements/CORE-TIMING-CORRECTNESS.md)、DESIGN §6.5、§12.2、§12.4；不改变 DEC-015、DEC-031、DEC-038 的业务语义。

## DEC-040 — 编译期 SubWorkflow Group Metadata

状态：2026-12-16 负责人确认最终验收。验收提交 `236e43539316335db66f0d0e96a9ce4f23f512fa`，生产源码树 `f2686f505c4c0d10b48267f7f568a564131fc7b3`；原 Windows Stream Timeout 测试假设问题已定向修复。见 [最终验收](reviews/SUBWORKFLOW-GROUP-METADATA-ACCEPTANCE.md)。

决策：在 WorkflowIR 中保留轻量只读 Group Metadata，描述实际 SubWorkflow placement 的身份、直接父 Group、原始名称、被引用 Workflow ID/Version 和最终保留的直接 Node 成员。按真实 placement 路径确定性标识，Group ID 在单个 IR 内唯一，与运行 Node ID 分离；展开和逐层裁剪同步保留真实归属，不解析 Node ID 前缀。只保留最终有效 Group（含仅有有效后代者）。不增加原有图合法性检查，不改变现有展开、边界、执行及恢复语义。

原因：静态 Compiler 拥有准确的展开和裁剪事实；若 Host 重新解析定义或通过 slash 前缀推断，会重复编译逻辑，并在特殊 ID、嵌套裁剪及重复引用时产生错误。参考 V2 已有 WorkflowGroupIR 与 UI 的真实消费需求，仅补充当前 Compiler 缺失的结构元数据。

后果：增加公开 IR 字段（默认空 tuple）及类型，不影响已有调用和执行协议；元数据与 IR 共享。Host 自行完成 Metadata 投影、序列化及存储，UI 自行布局和折叠；不增加 Revision、Fingerprint、Group Runtime、Codec 或 Host 依赖。既有 DEC-035 与 Phase 5 执行契约保持有效。

依据：[DESIGN §4.3.1](DESIGN.md#431-subworkflow-group-metadata已实现并验收)、[专项维护需求](requirements/SUBWORKFLOW-GROUP-METADATA.md)。

## DEC-041 — Context 作为 Invocation 默认公开产物

状态：2026-12-16 负责人选择方案 A（默认返回 Context）；2026-12-17 负责人确认最终验收。源码基线 `b53e5c02a8ba6aca75f42b067f427f4da1251a21`，生产源码树 `773db43b1061b767d4c5b88676fc46ab7a676b1d`。见 [最终验收](reviews/INVOCATION-RESULT-CONTEXT-ACCEPTANCE.md)。

决策：InvocationResult 增加只读 context: Mapping[str, Any]，始终可读（无值为空 Mapping），不增加 return_context 配置。当前 resident result/watch 使用 Live Context，非终态稳定边界返回独立顶层快照，终态保留最终已提交 Context；completed、failed、cancelled 同一规则。业务值继续共享原生引用、语义只读，不深拷贝、不编码、不校验业务类型。保留单一权威 Context 容器，不维护运行期镜像。Context Patch 的已提交变化纳入现有 Watch 观察；不增加历史或事件协议。

原因：初始 Context 和执行后 Context 同属 Invocation 的业务状态；让调用者直接获得完整结果，无须为输出共享状态额外构造出口 Node 或依赖 Trace/Checkpoint。拒绝可选 return_context 模式的额外配置及恢复语义分支。终态 Context 的业务数据生命周期因 Result 持有而延长，这是负责人接受方案 A 的成本；Host/应用自行管理结果引用、提取、编码、持久化与后续 Invocation 输入，Core 不管理 Session。

后果：补充 DEC-007、016、020、028、031 的产物及观察语义（取代终态必须释放 Context、Context 变化不属于 Watch 的旧描述）；其余 Patch 原子性、稳定边界、调用协议、Event 和 Checkpoint 格式、Unload/Load 及所有权继续有效。不增加 Runtime Event/User Event 类型或数据，不创建终态 Checkpoint，不新增外部 Context 写接口、历史快照管理、缓存或释放 API。

依据：DESIGN §11、§12、§12.1、§12.4，[专项维护需求](requirements/INVOCATION-RESULT-CONTEXT.md)。

## DEC-042 — 通用 Invocation 级 Runtime Bindings 与独立嵌套隔离（2026-12-23）

**状态：已验收（2026-12-23 负责人确认，源码提交 `0cdc526`）。见 [最终验收](reviews/RUNTIME-BINDINGS-ACCEPTANCE.md)。**

背景：同一份不可变 `WorkflowIR` 常被多个独立 `Invocation` 并发复用（例如多会话 Agent 或多租户编排）。现有 `Invocation.context` 是默认进入 `InvocationResult` 与 `checkpoint()` 的业务数据，不适合存放不可序列化的运行期外部对象（如 HTTP Provider、ToolSet、Mailbox 或服务句柄）；而为每次执行重编闭包 Workflow 会破坏 `WorkflowIR` 复用。同时，实施前探针发现：在外层 Operator 同一 Task 内直接运行独立内层 `Invocation` 时，内层同步 Hook 与事件回调会经 `ContextVar` 看到外层活跃的 `RuntimeAPI`，引入 `bindings` 后会造成跨 Invocation 依赖串扰。

决策：
- 在 `Invocation.__init__`、`Invocation.load`、`Invocation.from_checkpoint` 增加可选 `bindings: Mapping[str, Any] | None = None`；在 `RuntimeAPI` 增加只读 `bindings` 属性。`bindings` 仅校验顶层为 `str`-keyed Mapping 并浅隔离顶层容器，值原样共享引用。
- 延续 `DEC-036` R13：普通同步 Hook 与非流式阶段 `UserEventMapper` 不获得 `RuntimeAPI`；有效流式 Segment 内的 `StreamReducer`、`chunk` Mapper 与 `chunk` Handler 保留既有 `RuntimeAPI` 可见性并可读 `bindings`（仍禁止 `suspend()`，不做逐 Chunk 权限切换）；Hook/Event Context 不新增 `bindings` 字段。
- 独立嵌套 `Invocation` 严格隔离外层 `RuntimeAPI` 与 `bindings`：在构造初始化、驱动、控制/响应及状态管理边界内临时隔离外层 `ContextVar` 并在退出（含异常/取消）后恢复；内层未传 `bindings` 时为空映射，不继承外层；`result`/`watch()` 只读观察不遮蔽调用方 `RuntimeAPI`。普通同 Task 函数调用、`await` 与编译展开 `SubWorkflow` 保持共享。
- 隔离边界限定于 Core 自身自动行为：Core 不自动将 `bindings` 采集或发布至 `Context`、`Result`、`Checkpoint`、`Watch` 与两类 Event；开发者主动将其作为业务值传递时遵守既有原生数据契约（`DEC-027`/`DEC-029`）。
- 权限失效与引用释放分离：由 `RuntimeState` 持有驻存期权威绑定，Segment/Slot 退出、`unload()` 及终态及时解除引用，避免过期 `RuntimeAPI`、`Suspension` 或派生 Task 间接滞留绑定对象；Core 不管理绑定对象的打开/关闭生命周期，不提供 DI 框架或服务注册表。

原因：清晰分离「可持久化业务状态（`Context`）」与「进程内活体依赖（`Bindings`）」，消除嵌套独立 Invocation（如 Sub-Agent 工具）的跨实例串扰隐患，同时在最小改动下保持结构轻量与零第三方依赖。

后果：延续 `DEC-011`、`DEC-021`、`DEC-027`、`DEC-036` R13、`DEC-038`、`DEC-041`，不改变 Checkpoint 结构版本与既有核心控制/调度语义。外部负责在 `load`/`from_checkpoint` 时重新绑定运行期对象并自行管理其资源关闭。

依据：DESIGN §7、§9、§12.4，[专项维护需求](requirements/RUNTIME-BINDINGS.md)。

## DEC-043 — User Event 逐事件持久化声明

2026-12-30 · 实现 `cf0d79b` 已验收。仅扩展 DEC-037 的最终字段集合。

流式增量需要实时消费，完整响应可单独保存。统一按事件名或阶段推断会要求 Host 理解业务，同时无法区分同类型事件的不同用途。因此 Mapper 在 UserEventSpec 上声明 persist，默认 True，Core 原样透传到 UserEvent。False 只禁止该条事件进入 Host 历史，保留交付与编号。存储实现仍归外部。

详见 [专项需求](requirements/USER-EVENT-PERSISTENCE.md)。
