# Phase 3.1 语义审查修复与验证

本轮从 `core` 的 `8fc7880` 开始。该提交的 Core 源码和测试与 `a9591bf` 一致。修复对照[综合审查](../reviews/PHASE3.1-REVIEW.md)与[语义补充审查](../reviews/PHASE3.1-SEMANTICS-REVIEW.md)，沿用仍适用的旧修复，排除 S2 撤回的 R8a 限制。依照 [AGENTS.md](../../../../AGENTS.md) 的文档权限，本轮记录在报告目录，验收状态由负责人决定。

## S1–S6 结论

| 条目 | 修复或验证结果 |
| --- | --- |
| S1 流式续体 | 显式 OperatorContract 下，无返回注解或返回 `Any` 的普通段可挂起并进入已声明的流式续体。编译器继续拒绝明确声明普通终态的流式组合。运行期先区分 Suspension 和正常返回。配置 Stream 的普通段实际返回普通结果时，以不可重试的 `operator_contract` 失败，Reducer 和下游均不会执行。回归覆盖 Entry、普通中间续体、真实 Chunk 规约，以及实际返回与 Suspension 注解不符的情况。 |
| S2 终止路径 | 显式契约下，Entry 仅声明 Suspension 且没有注册续体仍可编译，实际返回无合法目标的 Suspension 时才失败。重复和自我挂起继续可用，直至外部取消。 |
| S3 Runtime API | 每个并发槽复用内部授权上下文。每一段按需创建自己的 API 实例，无续体 Operator 仍可访问 API 并构造后丢弃 Suspension。覆盖了派生 Task、过期能力、同一 Map 槽下一 Unit 的隔离。 |
| S4 错误来源 | Core 产生的 Runtime API 使用错误归为不可重试的 `suspension_contract`。业务代码自行抛出的 `ContractError` 仍按 RetryPolicy 处理，已捕获的 API 错误按 Handler 实际结果结算。外部取消和内核异常的传播有独立回归。 |
| S5 行为保留 | 恢复了 `fail_fast` 清理期间先 Pause 再 Cancel、循环回边暂停后继续下一轮，以及 Map Segment 意外退出时 Drive 收尾的直接回归。嵌套 Shared Header 的挂起与恢复、累计结果、Context 先提交再评估 Condition 等仍由功能测试覆盖。 |
| S6 语义和文档 | 只调整已确认的执行边界。本轮未修改 DESIGN、需求、Review、Roadmap 或 README。当前 DESIGN 对 R1 的待对齐标记仍在，留给有文档维护权限的 Plan 或 Review Agent。 |

## R1–R8 结论

| 条目 | 修复或验证结果 |
| --- | --- |
| R1 最终校验计时 | Handler 或 Stream 结算实际经过的执行预算，之后才校验普通最终输出或 Suspension 的目标、Request 和 Segment Output。Resume Response 校验也在预算外。两类最终捕获结果均仍须通过契约。回归涵盖多次 Suspend/Resume、Paused 等待、Response 捕获和 pausing 中仍在执行的 Segment。 |
| R2 数据驻存 | 到期 Retry 的执行记录改在短生命周期的 RuntimeState 方法内处理。非零 Backoff 后 Map 已提交小结果时，其聚合输入和输出可在无关分支结束前释放。下文记录大对象对照数据。 |
| R3 API Retry | 非法流式挂起、过期能力和派生 Task 权限错误均不触发重跑 Entry，详见 S4。 |
| R4 Pause 与 Stall | 只剩等待中的 Suspension 时，显式 Pause 与自然挂起使用同一套 quiescence 检查。故障注入的缺失依赖仍报告 `WORKFLOW_STALLED` 并保留先前错误。合法的挂起 Join、嵌套 Shared Header 循环和具有待执行 Node、Continuation 或 Retry 的 Pause 继续成立。故障注入实验用于验证错误处理边界。 |
| R5 执行性能 | 保留统一 Segment 执行路径和有界 Map 槽。普通段不访问 Runtime API 时，省去其分配。三版本数据及 Profiling 见下文。 |
| R6 验收 | 本报告与原始测量记录本轮事实。已知的文档格式和链接问题仍待文档维护方处理，负责人验收仍有效。 |
| R7 阻塞后超时 | 同步 Handler、Continuation 或 Stream 超过剩余预算后抛普通业务异常时，按 Timeout 分类并应用对应 RetryPolicy。单独覆盖在清理中抛出内核 `TimeoutError` 时的传播。 |
| R8 推断 | 按 S2 保留 R8a/R8b 的运行时契约。独立声明的 `Annotated` 元数据可通过共享类型别名或显式最终 Contract 对齐，编译错误给出这两种选项，字段约束继续生效。 |

P2 的 Backoff 继续使用所属事件循环的单调时钟。测试覆盖 Pause 取消活跃 timer、恢复时等待原 deadline 的剩余时间，以及暂停期间到期后立即具备重试资格。Phase 4 仍需定义跨时钟域的恢复表示。P6 的实时只读视图和稳定边界快照继续保持不同的生命周期。

## 验证

全量 Workspace 和隔离 Core 测试各通过 **364 项**，并将 RuntimeWarning 和 pytest 的不可报告异常警告视为错误。全仓 Ruff lint、源码/测试/Benchmark 格式检查、Git 差异检查、wheel 和 sdist 构建通过，Queue 示例输出 `8`。全仓 Ruff 格式检查仍报告基线中 `DESIGN.md` 与语义审查的两个文件。语义审查第 7 行的两条相对链接也仍指向归档前位置。这些文件属于当前 Coding Agent 的只读范围。

## 性能与 Profiling

Core 矩阵在 Python 3.12.16、Pydantic 2.14.4 环境下顺序执行三个版本，每项预热一次并采样五次，共 30 项。同口径数据来自 [Phase 2 原始数据](../../benchmarks/phase2-invocation-control/semantics-review-core-18567ff.json)、[审查基线原始数据](../../benchmarks/phase3.1-resumable-execution/semantics-review-core-a9591bf.json)与[修复版原始数据](../../benchmarks/phase3.1-resumable-execution/semantics-review-core-followup.json)。修复版测量对应 Core 源码树 `3d177001757334ed48a42e7affcaf0be81a1a63a`。下表为毫秒，方括号内是样本最小值与最大值。

| 工作负载 | Phase 2 `18567ff` | 审查基线 `a9591bf` | 本轮修复 |
| --- | ---: | ---: | ---: |
| 10,000 节点同步链 | 291.90 [289.70–293.84] | 346.27 [345.32–349.58] | 346.66 [345.25–347.65] |
| 10,000 节点异步链 | 316.51 [312.56–320.94] | 373.77 [373.44–375.59] | 370.94 [368.06–375.57] |
| 10,000 分支 Join | 241.61 [240.16–245.19] | 263.96 [258.78–274.96] | 263.27 [255.35–278.44] |
| 100,000 轮固定循环 | 8,411.43 [8,389.67–8,508.36] | 9,013.59 [8,971.35–9,030.78] | 9,001.99 [8,991.60–9,169.01] |
| 100,000 Unit 同步 Map | 279.48 [278.39–282.94] | 366.81 [365.79–368.20] | 323.61 [321.60–327.29] |
| 100,000 Unit 让步 Map | 407.44 [405.34–410.10] | 497.55 [496.92–498.23] | 454.89 [454.04–458.03] |

按工作负载的相对变化取中位数，审查基线较 Phase 2 慢 12.09%，修复版较 Phase 2 慢 9.58%，修复版较审查基线快 1.25%。相对审查基线，同步 Map 降低 11.78%，让步 Map 降低 8.57%。短链、Join 和 Loop 的固定 Segment 成本仍然存在。

独立 `cProfile` 测量覆盖短同步/异步链、Join、Loop 和同步/让步 Map。在四次各 10,000 Unit 的同步 Map 中，审查基线构造了 40,000 个 Runtime API 实例，本轮普通 Unit 未调用该构造器。`execute_segment` 自耗时从 69.54 ms 降到 36.95 ms，Unit 准入仍约 24 ms。链与 Join 的 DAG 传播、Loop 边界结算仍是主要热点，未为这些场景引入第二条 Executor 路径。 [Profiling 脚本](../../benchmarks/phase3.1-resumable-execution/profile_core.py) · [Phase 2](../../benchmarks/phase3.1-resumable-execution/semantics-review-profile-18567ff.json) · [审查基线](../../benchmarks/phase3.1-resumable-execution/semantics-review-profile-a9591bf.json) · [修复版](../../benchmarks/phase3.1-resumable-execution/semantics-review-profile-followup.json)

控制 Benchmark 的 10,000 Unit 挂起、部分重复挂起、Pause 和恢复的中位耗时由 160.57 ms [156.42–172.80] 降到 152.10 ms [145.81–162.94]，各七次采样。32 个 Invocation 的控制压测中位数为 17.66 → 17.83 ms，各三次采样。两次比较的样本范围有重叠。Phase 2 没有可直接对照的 Resume 负载。 [审查基线控制数据](../../benchmarks/phase3.1-resumable-execution/semantics-review-control-a9591bf.json) · [修复版控制数据](../../benchmarks/phase3.1-resumable-execution/semantics-review-control-followup.json)

## 数据驻存实验

一次 Map 在非零 Backoff 后完成第二次 Attempt，将一个 100 MB 输入和一个 100 MB 输出规约为小型出口结果。取样时另一分支仍处于受控 await。

| Python traced allocation | 审查基线 | 本轮修复 |
| --- | ---: | ---: |
| 峰值 | 200,018,726 B | 200,018,886 B |
| Map 已提交，独立分支仍未结束 | 200,014,170 B | 12,424 B |
| Drive 结束 | 2,620 B | 2,620 B |

修复后两个中间快照的弱引用在 Drive 结束前均已失效。部分完成的 Map 在 Pause 时仍持有必要的两个大值，Cancel 后降至 11,576 B。终态 Invocation 保留已提交的 100 MB 出口和已确认错误，释放 Invocation 后只余 6,252 B。恢复 Map 压测的峰值与最终保留量均为 6,162,917 B 和 656 B，与审查基线一致。这些数字是特定负载的 Python 分配测量。 [控制实验脚本](../../benchmarks/phase3.1-resumable-execution/run_invocation_control.py)
