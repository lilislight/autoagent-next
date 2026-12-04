# AutoAgent Core — Phase 3.1 Consolidated Review & Follow-up

## 1. 审查范围与结论

- 分支：`core`；被审查实现：`a9591bf098008b38d8131f0909581364de863769`。
- 原始需求基线：`d50d3b0190ea3c1d522520e8b45d45bf24ef7c4f`；已验收 Phase 2 基线：`18567ffd8d5e88ac9a8f6870ee826eb17cef3da7`。
- 依据：原始及更新后的 PHASE3.1.md、实现前五项边界讨论、实际源码与测试、实现验证报告、原 R1–R6 审查及负责人转交的独立 P1–P6 审查。

本文替代原 R1–R6 报告，是合并后的唯一审查清单。重复项合并，不要求分别修复。主体架构和功能基本符合预期，应保留 RuntimeState、显式 Continuation、Segment 级 Pause、批量 Resume、单一 Drive、累计 Result、终态结果保留和最小必要驻存。不要求推翻架构或扩大下一阶段功能。

**建议暂不关闭 Phase 3.1，完成以下对齐、修复和验证后，由项目负责人最终验收。**

证据说明：本文通过 GitHub 读取固定提交的源码、需求、测试及旧基线进行静态复核。329 项测试通过及性能、内存数字来自实现方报告；独立报告另称运行了 10 组边界对抗测试，本文引用其复现结果，但未独立执行这些实验或全量测试。待验证风险不等同于已复现缺陷。

## 2. 问题总览

| ID | 优先级 | 问题 | 性质 |
| --- | --- | --- | --- |
| R1 | 高 | Timeout 最终校验边界及原需求文档修改 | 明确需求偏差，需对齐 |
| R2 | 中高 | 已完成中间数据的无效引用驻存 | 额外引用路径已确认，需实测 |
| R3 | 中 | Runtime API 契约错误触发 Retry | 已确认缺陷，合并 P1 |
| R4 | 中 | Suspend / Pause / Stall 结算一致性 | 待验证风险 |
| R5 | 中高 | 普通执行性能回退 | 已报告回退，合并 P5 |
| R6 | 中 | 需求变更及 Roadmap 验收状态 | 文档治理及最终验收 |
| R7 | 中 | 同步执行超时后抛业务异常的分类 | 已确认缺陷，新增 P4 |
| R8 | 低 | 编译器明显无效声明及 Annotated 推断边界 | 局部校验建议，部分采纳 P3 |

P2（Backoff 单调时钟）和 P6（Result 活视图）不属于当前功能缺陷；P3 拆分处理。见第 10、11 节。不要将另一份报告全部建议直接转化为强制实现需求。

## 3. R1 — Timeout 最终校验边界与原需求偏差

源码：[executor/unit.py:63–144](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/executor/unit.py#L63-L144)。

普通最终输出捕获发生在 deadline 检查之后；Suspension 的 Request、Segment Output 捕获却发生在剩余预算计算之前，校验耗时仍消耗 Attempt Timeout。实现提交还在 PHASE3.1.md 增加：

> Suspension request and segment-output validation consume the segment budget. Ordinary final output validation keeps its existing position after the execution deadline check.

原始需求未完全展开新增校验的计时边界，开工前反馈明确推荐两类最终校验均不计时。当前不对称规则与反馈不一致。应先完成语义对齐，不以实现提交自行修改需求作为验收依据。

### 目标行为

| 区间 | 消耗 Attempt Timeout |
| --- | --- |
| Entry / Continuation Handler 执行、普通 await | 是 |
| Stream 消费、Chunk 校验、Reducer | 是 |
| pausing 时仍在执行的 Segment | 是 |
| 普通最终 Output 捕获及校验 | 否 |
| Handler 返回后 Suspension 目标、Request、Segment Output 捕获及校验 | 否 |
| 外部 Resume Response 校验 | 否 |
| 挂起等待、paused、调度/并发槽位等待、Retry Backoff | 否 |

Handler 或 Stream 执行结束时结算累计预算；已超限则不能接受正常输出或 Suspension。在预算内返回时，之后的最终数据捕获不能消耗已结算的剩余预算，但仍须完成校验。Resume 不重置预算，Retry 才获得完整预算。保留 Phase 2 普通执行的计时边界和协作式超时语义。

若负责人另行确认两类最终校验都计时，应显式记录对 Phase 2 行为的改变；不能默认采用当前不对称方案。

### 验收

使用可控时钟或可重复的慢校验实验比较相同 Handler 耗时、不同最终捕获成本的普通返回和 Suspension。覆盖多次 Resume、Pause、调度等待、Stream、Retry、pausing 期间耗尽预算及 R7 的异常路径。同步修正需求、README、验证报告及测试，不只修改文档。

## 4. R2 — 已完成中间数据的无效引用驻存

源码：[runtime/runtime.py:335–415](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/runtime/runtime.py#L335-L415)，重点 345–352 行。

`_drive_segments()` 处理到期 Retry 时，局部变量 `execution = state.executions[key]` 在该 Node 完成并从 RuntimeState 移除后仍可能存活，直至被覆盖或 Drive 结束。它可能持有 Map Aggregate 所需的输入、Unit Outputs 和 Context。其他到期 Retry 局部引用也应检查。这是明确的额外引用路径，不是已经实测的永久泄漏。

### 目标及验收

中间数据寿命由实际消费者决定，不应受无关 Driver/Worker 执行帧寿命影响。

- 分支 A：Map + 非零 Retry Backoff + Aggregate，处理约 100–200 MB 可释放中间数据，最终只提交小结果。
- 分支 B：受控长时间 await，确保 A 完成聚合/发布后 Drive 仍运行。
- 在 A 完成、B 释放前测量存活分配和引用可达性，对比 Drive 结束后的结果。
- 检查 Driver、Unit、已消费响应、Segment 及取消/异常清理路径的类似引用；按真实消费者判断，不要求任意时刻内存立即归零。
- 保留大型 payload 暂停、挂起、取消及终态保留测试。

累计出口 Outputs 和确认 Errors 是有外部消费者的最终产品，不得通过丢弃它们降低内存数字。不需要重写 RuntimeState。

## 5. R3 — Runtime API 契约错误与 Retry 分类

合并原 R3 与独立 P1。源码：[suspension.py:36–61](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/suspension.py#L36-L61)、[executor/unit.py:43–52](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/executor/unit.py#L43-L52)、[114–228](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/executor/unit.py#L114-L228)。

非法返回的 Suspension 已正确归类为 suspension_contract，不重试。但 RuntimeAPI.current()/suspend() 在非法 Task、过期能力或流式 segment 中抛出的 ContractError，若传播到 Handler 或 Stream 消费边界，会被包装为 phase="operator"；默认 RetryPolicy 可重试 Exception。

独立报告复现：Entry 挂起、异步生成器续体先 yield 一个 chunk 后非法 Suspend、RetryPolicy(max_attempts=3)，Resume 后触发 Retry，Entry 再次执行并挂起。源码支持该结果。问题是错误分类，不是权限隔离失效。

### 目标及验收

- Core 自己产生的 Runtime API 使用/授权错误应为不可重试的契约错误，与非法返回 Suspension 一致。具体异常类型和分类名称不限。
- 不粗暴改变用户业务代码自行抛出的所有 ContractError 的 Retry 语义。
- 用户主动捕获并处理 API 错误后，按 Handler 最终实际结果结算。
- 测试流式 Handler/续体、过期能力、派生 Task 错误传播、普通 Handler 的直接非法访问；未捕获的 Runtime API 错误不得导致重新执行 Entry。
- 保留正常业务异常 Retry、合法嵌套 await、未返回 Suspension 无行为、清理及异常传播语义；注意 Stream 消费和必要清理的分类一致性。

## 6. R4 — Suspend / Pause / Stall 结算一致性

源码：[scheduler/quiescence.py](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/scheduler/quiescence.py)、[runtime/runtime.py:364–415](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/runtime/runtime.py#L364-L415)。

新增 quiescence.py 从有效 Suspension 推导潜在可解析依赖、Loop Scope 和 Boundary。目标正确，但预测逻辑与真实 Scheduler 有语义重叠。此外，pausing 且无活跃 Task 时，只要 state.ready 或 state.executions 存在就可能直接返回 paused，绕过 Quiescence 检查。

需要验证仅剩挂起工作时，是否会把已经能够确认的真实 Stall 伪装成暂停。尚未证明一般合法 Workflow 存在此缺陷；仍有合法后续工作的正常 Pause 不能被误判为 Stall。

### 目标及验收

- 合法挂起不是 WORKFLOW_STALLED 或 WorkflowNoOutput；已能确认的真实 Stall 也不能被独立挂起掩盖，应保留已有真实错误并按 Invocation 级错误结算。
- 显式 Pause 优先于自然 Suspend；仍有合法工作则 paused，无合法工作则按真实结算结果处理。
- 不仅凭没有活跃生产者断言依赖永久无法解决，考虑后续 Segment、Skip/Fail 传播及 Loop Boundary。
- 补充 Join 多分支、嵌套及 Shared Header Loop、Loop Exit/Back Edge、两种 continue policy 与挂起/暂停的组合验证。
- 可用与现有 Stall 测试一致的故障注入验证真实缺失依赖，在自然挂起和显式 Pause 两种边界分别测试；不要将人为故障注入描述成普通合法 Workflow 的已知错误。
- 有合法 ready work 或 retry deadline 时，Pause 应保留而不执行这些工作；不能为了判断 Stall 执行本应暂停的 Segment。

不要求另建完整 Scheduler、复杂未来可达性预测或重写算法。如果验证证明当前行为正确，提供测试和解释即可关闭。

## 7. R5 — 普通执行性能回退

合并原 R5 与独立 P5。来源：[REPORT-RESUMABLE-EXECUTION.md](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/REPORT-RESUMABLE-EXECUTION.md)。30 项 benchmark 每项三次样本，对比 Phase 2 相对耗时变化中位数 +13.28%。

| Workload | Phase 2 | Phase 3.1 | 耗时变化 |
| --- | ---: | ---: | ---: |
| Sync Chain 10k | 294.67 ms | 347.29 ms | +17.9% |
| Async Chain 10k | 315.77 ms | 370.91 ms | +17.5% |
| Wide Join 10k | 238.52 ms | 260.76 ms | +9.3% |
| Fixed Loop 100k | 8,398.01 ms | 8,999.96 ms | +7.2% |
| Sync Map 100k | 277.72 ms | 365.58 ms | +31.6% |
| Yielding Map 100k | 416.90 ms | 500.68 ms | +20.1% |

普通 Segment 同样构造 RuntimeAPI、获取 current_task、设置/恢复 ContextVar，并管理 NodeExecution、Unit 和控制结果。这些是源码可见的候选开销，不是已经 Profiling 测得的热点占比。认可有界 Map Slot 复用，不退回每 Segment 创建独立 Task。

### 目标及验收

- 先 Profiling 短同步/异步 Operator、链、Join、Loop、Map，定位可避免的开销。
- 尽量不为未使用的可选功能付费，维持统一执行语义及执行路径；不默认引入两套 Executor。
- 独立报告建议无 continuations 时跳过 RuntimeAPI 或 current() 直接报错。不能直接采用：现有普通 Operator 可以获取 Runtime API 并构造未返回的 Suspension，目标等实际在返回时校验；未来 Runtime API 也不只提供 Suspend。可评估惰性创建或其他低成本能力管理，但不能改变原有行为或隔离约束。
- 不以削弱值隔离、权限、Timeout、取消、异常处理及正确性换取性能。
- 同一环境、相同 workload、预热及充分重复样本，比较 18567ff、a9591bf、修复版，报告中位数、波动、热点及优化幅度。覆盖真实 Suspend/Resume/Pause 和内存负载。
- 不设未经讨论的硬性性能阈值，也不要求零回退。说明剩余成本是否必要，由负责人验收。

## 8. R6 — 需求文档修改与 Roadmap 验收状态

对比 [原始需求 d50d3b0](https://github.com/lilislight/autoagent-next/blob/d50d3b0190ea3c1d522520e8b45d45bf24ef7c4f/PHASE3.1.md) 与 [实现提交 a9591bf](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/PHASE3.1.md)。

| 实现提交中的需求修改 | 审查结论 |
| --- | --- |
| Runtime API 限定当前 Segment 所属 Task | 与实现前反馈一致，保留 |
| Request 限定 JsonValue | 保留 |
| 显式最终 Contract 允许兼容较窄注解；隐式推断要求一致 | 保留 |
| 非法返回 Suspension 不重试；未返回 Suspension 无行为 | 保留 |
| Suspension 校验计时，普通最终输出校验不计时 | 与反馈不一致，按 R1 对齐 |
| 示例排版变化 | 非语义修改，无需回滚 |

不整体回滚已对齐的补充约束，不将未获确认的实现决策写成已批准需求。如果负责人在其他渠道明确确认了不同规则，列出依据并先对齐。没有证据表明修改者蓄意绕过需求。

ROADMAP.md 已标记 Implemented and verified。实现方通过测试是有效记录，但不等于项目负责人最终验收。建议改为已实现、验收中，保留真实验证结果；最终关闭由负责人决定。后续业务语义变更应说明并对齐，不自行改需求以使实现差异消失。

## 9. R7 — 同步 Operator 超时后抛异常的分类

独立报告 P4 新增，源码复核确认：[executor/unit.py:86–97](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/executor/unit.py#L86-L97)。同一问题已存在于 [Phase 2 executor/unit.py:79–100](https://github.com/lilislight/autoagent-next/blob/18567ffd8d5e88ac9a8f6870ee826eb17cef3da7/packages/autoagent-core/src/autoagent/core/executor/unit.py#L79-L100)，不是 Phase 3.1 独有回归，但应随 Timeout 修复。

asyncio.timeout_at() 依赖事件循环调度超时回调。同步 Handler 阻塞超过 deadline 后抛普通业务异常时，timer.expired() 可能仍为 False；except 分支重新抛出 ExecutionFailure("operator", ...)，绕过正常返回路径的 deadline 检查。

独立报告实测：TimeoutPolicy(0.02)，同步 Handler sleep 0.08 秒后 raise ValueError，实际为 operator / ValueError，而非 timeout / UnitTimeoutError。源码支持该结果。错误分类还会影响 retry_on 判断。

### 目标及验收

- Handler/Stream 结束或发生普通业务异常时，依据实际累计执行时间判断预算是否耗尽，不仅依赖 timer.expired()。
- 普通业务异常已超出预算时按 Timeout 结算，未超限保持业务异常语义。保留适当异常诊断。
- 不意味着能强制中断同步 Python，也不能借超时吞掉内核缺陷、外部取消或确定性的 Runtime API 契约违规；与 R3 不可重试原则保持一致。必要时明确同时发生时的错误优先级。
- 测试同步 Entry、同步 Continuation（累计剩余预算）、普通异步超时、Stream 中同步阻塞的可比路径；区分 ValueError 和 UnitTimeoutError 的 retry_on 验证选择正确。
- 与 R1 统一计时截止点，不混入最终数据捕获耗时。保留未超时异常及取消回归测试。

## 10. R8 — 编译器静态契约检查的边界

独立报告 P3 含三个不同问题。源码：[compiler/compiler.py:263–414](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/compiler/compiler.py#L263-L414)。

### R8a：Entry 只声明返回 Suspension，且没有 continuation

显式 OperatorContract 时，_operator 的 results/chunks 为空仍可通过编译。Entry 明确只返回 Suspension 且 continuations 为空时，没有合法挂起目标，也没有声明的业务终态。建议在编译期拒绝这一明显矛盾的静态声明，补充最小测试。

这属于静态校验完善，并非 Runtime 已错误接受无 continuation 的挂起：真正返回时当前实现已拒绝非法 target。保留 Entry 声明可返回业务值或 Suspension 时的运行时校验，以及构造但不返回 Suspension 无行为的规则。不静态分析方法内部的动态 target。

### R8b：有合法 continuation，但所有 handler 仅声明 Suspension

不采纳一律禁止零终态 handler 的建议。原要求允许重复/自我挂起，且明确不要求静态证明动态目标选择或分支终止。长期交互 Operator 可能一直等待响应，最终由外部 Cancel 结束；不额外限制这种模型。

无显式 Output Contract 且无法推断时，现有编译失败合理。有显式 Output Contract 且有合法 continuation 时，不仅因没有声明可终止 handler 而拒绝；每次实际返回仍须通过运行时校验。不保证未来必然完成。若负责人以后要求必须声明正常终态，再作为新约束讨论。

### R8c：相同 Annotated 约束独立声明时推断失败

独立报告复现 entry 标注 Annotated[int, Field(gt=0)] | Suspension，continuation 独立书写 Annotated[int, Field(gt=0)]，无显式 Contract 时因两个 FieldInfo 实例不等而失败。_infer_contract 当前直接比较注解对象，源码与报告一致。

这是有限的注解推断可用性问题，不是业务值校验失效。原要求只在终态注解一致时自动推断。优先复用共同类型别名或显式声明共同 Output Contract，明确编译错误和文档说明。如果能低成本、安全地支持语义等价的重复注解，可补充实现及测试；不要求通用 schema/metadata 等价比较系统，不得简单剥离约束便认为类型等价。

R8 采用小范围契约验证，不扩展为控制流可达性或终止性分析。

## 11. 独立报告中不作为当前功能缺陷的事项

### P2 — Backoff 使用 loop.time()

runtime/runtime.py:345–352、375–380、510–521 使用 owning event loop 的单调时钟保存 Retry 到期时间。Phase 3.1 同一 Invocation 保持同一拥有者 event loop，暂停时该时钟仍推进。现有方案满足本阶段 Backoff 是实际经过间隔而非执行时间的行为，也不保留跨暂停活跃 timer。

原需求 §10 说的是 “Later durable restoration must not depend on a process-local timer handle or incompatible monotonic clock origin.” 这是未来 durable restore 的时钟域约束，不要求本阶段实现跨进程时间表示。

- 不要求现在改成 time.time() 或墙钟计时；墙钟跳变可能破坏本地 elapsed-time 语义。
- Phase 4 checkpoint/load/unload 必须设计可恢复的 Retry deadline 表示，确保卸载期间计入等待；不能直接使用旧进程的 monotonic deadline。
- 当前继续验证暂停时 Backoff 经过、恢复后剩余等待正确、稳定边界无活跃 timer。记录未来兼容约束，不当作 Phase 3.1 阻塞缺陷。

### P6 — InvocationResult 实时活视图及边界快照

源码：[runtime/result.py:39–103](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/runtime/result.py#L39-L103)、[runtime/runtime.py:143–148](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/runtime/runtime.py#L143-L148)。

独立报告观察到保存 live = inv.result 后，Resume 完成使 live.state.status 更新为 completed。现象正确，但不违反需求，也不代表外部可修改内部数据。PHASE3.1.md §6 明确允许轻量只读 live view，并要求控制返回的稳定边界结果不可随执行变化；README 已说明两种语义及 detached business value lookup。

- 保留实时观测与边界快照的区别。不为形式统一反复复制全量数据，不增加无必要的公共 API。
- 验证控制返回的历史边界快照不变、实时观测更新、外部不能经公开接口修改内部数据；保持 O(1) 观测入口及大型值按需物化。
- repr 缺少状态等信息可作为低优先级易用性改进。若调整，仅显示生命周期及必要计数，不自动物化或打印完整大型/敏感 Request、Output。不是验收阻塞项。

## 12. 交付与验收

本轮仅修复及验收 Phase 3.1，保留已确定的 API、执行粒度、控制矩阵、原子 Resume、累计结果、终态所有权和最小驻存原则。不引入 Spawn/Await、Signal/Mailbox、Checkpoint、Load/Unload、动态 Operator Resolver 等后续功能。

交付时：

1. 对 R1–R8 逐项说明是否复现、根因、处理结果、需求/测试变更及剩余限制。R4 等待验证事项可用可信实验和解释关闭，不要求修改正确代码。R8b、P2、P6 不作为必须实现的新行为。
2. 执行 AGENTS.md 规定的隔离 Core 测试、全 workspace 测试、lint、format check、package build。保留 Phase 2 仍有效的行为、清理和异常传播测试，只替换明确废弃的旧契约。
3. 提供 R1/R3/R7 的针对性行为验证、R4 的组合边界验证、R2 运行中大中间数据驻存实验及 R5 同口径三版本 benchmark 和 Profiling 结论。
4. 更新受影响的需求、README、验证报告及 Roadmap，区分本轮修复、待确认建议及 Phase 4 约束；不将实现方测试通过等同于最终验收。
5. 提供最终提交 SHA、涉及文件及实际验证数据。未运行测试不得写为通过，推测不得写成实测。最终关闭由项目负责人确认。

目标：完成一致、简洁、可验证的单 Invocation resumable execution 基础，不为消除审查清单而制造新的复杂性。
