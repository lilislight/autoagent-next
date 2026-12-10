# Phase 3.1 执行热路径优化报告

本轮从 `core` 的 `0b83646` 独立实现，对照 [性能需求](../requirements/PHASE3.1-PERFORMANCE.md)。性能基线为已验收的 Phase 2 `18567ff` 和 Phase 3.1 语义修复版 `71cba5c`。

## 实现与取舍

- 首次 Unit 在准入时只领取索引。只有成功挂起或进入待重试队列时才分配 `Unit`，保存跨 Segment 所需的状态。队列中的已有记录仍优先于新索引。Driver 和 Map Slot 共用一处索引推进逻辑，且在创建 Task 前完成领取，覆盖 eager Task Factory 的执行顺序。
- 精确的常见内置业务返回值可跳过三个 `inspect` 检查。类型按身份比较，自定义子类继续检查 awaitable 和 generator 协议。未声明的特殊返回值继续关闭并按原合约失败。Suspension 仍走原有的 `isinstance` 识别与校验。
- 保留 `execute_segment` 与 `_invoke` 的协程边界。以同一个 Handler/Stream 执行体和可选异步上下文合并两层的临时原型，按候选、原型、原型、候选的顺序各测七次快速矩阵。1,000 Unit 同步 Map 的中位数由 2.781–2.785 ms 增至 2.988–2.995 ms。该原型未进入交付，现有 Timeout 结算及内核异常归类保持同一执行体。
- Node 批量准备、调度与失效清理顺序保持原样。运行期间的数据仍由实际消费者持有，首次成功路径只省去无需跨边界保存的记录。

新增行为测试覆盖 eager 下普通与聚合 Map 的逐项执行和有序输出，普通、挂起和退避重试同批混合，以及有无 Timeout 时对内置子类、协程和两类生成器的拒绝与关闭。已有测试继续覆盖 Timeout 累计预算、异步清理、Context、RuntimeAPI、失败策略与跨边界快照。

## 验证

针对性测试通过 116 项。Workspace 全量和隔离 Core pytest 各通过 **376 项**，`RuntimeWarning` 和 pytest 的不可报告异常警告均按错误处理。全仓 Ruff lint、Core 源码/测试/Benchmark 格式、Git 差异检查、wheel 和 sdist 构建通过。全仓 format 仍报告 `DESIGN.md` 和 `PHASE3.1-SEMANTICS-REVIEW.md` 两处基线代码块格式问题，按 AGENTS.md 保留其内容。

## 同口径性能

在同一环境使用 Python 3.12.16、Pydantic 2.14.4 顺序测量。完整矩阵共 30 个工作负载，每项预热一次，采样五次。Phase 2 使用其归档脚本以适配旧 Result API，三份原始数据的工作负载键一致。优化版的 Core 源码树为 `24bf9b23176120a47007e3d8b6efb55318ab2bb2`。表中单位为 ms，方括号内为样本最小值和最大值。

| 工作负载 | Phase 2 `18567ff` | Phase 3.1 `71cba5c` | 优化版 |
| --- | ---: | ---: | ---: |
| 10,000 节点同步链 | 287.16 [286.70–291.84] | 346.90 [345.82–348.37] | 337.39 [336.66–341.25] |
| 10,000 节点异步链 | 311.54 [309.10–314.34] | 370.58 [369.05–372.55] | 361.48 [360.23–363.70] |
| 10,000 分支 Join | 238.88 [235.80–239.86] | 263.11 [260.32–279.29] | 252.51 [243.77–266.30] |
| 100,000 轮固定循环 | 8,364.34 [8,343.77–8,398.81] | 8,965.75 [8,937.67–9,026.16] | 8,972.18 [8,963.31–9,000.72] |
| 100,000 Unit 同步 Map | 276.13 [275.69–278.34] | 325.55 [324.50–340.73] | 264.77 [264.18–266.93] |
| 100,000 Unit 异步立即返回 Map | 282.57 [281.61–283.92] | 332.15 [331.05–332.48] | 271.61 [271.21–272.63] |
| 100,000 Unit 让步 Map | 405.67 [404.45–409.40] | 451.66 [451.03–452.50] | 388.49 [387.42–389.58] |

对每项中位耗时的相对变化取中位数，优化版较 `71cba5c` 降低 **2.10%**，较 Phase 2 仍高 **2.31%**。100,000 Unit 的三种 Map 较 `71cba5c` 分别降低 **18.67%**、**18.23%**、**13.99%**。同步链降低 **2.74%**。Join 测量降低 4.03%，样本范围有重叠。固定循环中位数增加 0.07%，样本范围有重叠，普通链和循环仍高于 Phase 2。 [Phase 2 原始矩阵](../../benchmarks/phase3.1-resumable-execution/hotpath-core-18567ff.json) · [Phase 3.1 原始矩阵](../../benchmarks/phase3.1-resumable-execution/hotpath-core-71cba5c.json) · [优化版原始矩阵](../../benchmarks/phase3.1-resumable-execution/hotpath-core-optimized.json)

独立的 `cProfile` 在四次各 10,000 Unit 的同步 Map 中，记录 `_take_unit` 自耗时 23.95 → 9.50 ms，`_invoke` 32.79 → 13.04 ms，`execute_segment` 36.94 → 35.98 ms。自耗时用于定位成本，端到端收益以墙钟测量为准。 [基线 Profile](../../benchmarks/phase3.1-resumable-execution/hotpath-profile-71cba5c.json) · [优化版 Profile](../../benchmarks/phase3.1-resumable-execution/hotpath-profile-optimized.json)

## 挂起恢复与驻存

10,000 Unit 的挂起、部分重复挂起、Pause 和批量恢复场景各采样七次。中位耗时从 151.12 ms [146.56–175.39] 到 152.47 ms [145.17–162.40]，两组范围重叠。32 个 Invocation 的控制压测各三次，中位数 17.56 → 17.88 ms，样本范围亦有重叠。Phase 2 缺少同语义的 Resume 工作负载。

- 恢复 Map 的 traced Python 分配峰值均为 6,162,917 B，释放后均为 656 B。
- 部分完成的 Map 在 Pause 时仍持有两个必要的大值，Cancel 后剩余分配为 11,576 → 10,552 B。
- 非零 Backoff 后已经完成聚合的 Map 在另一分支仍等待时，两个 100 MB 快照的弱引用在两版均已失效。这个时点的剩余分配为 12,424 → 12,814 B。
- 终态 Invocation 按原语义保留已提交的 100 MB 出口和确认错误，释放 Invocation 后剩余 6,252 → 5,838 B。

以上内存结果为指定工作负载的 Python 分配测量。 [基线控制与驻存数据](../../benchmarks/phase3.1-resumable-execution/hotpath-control-71cba5c.json) · [优化版控制与驻存数据](../../benchmarks/phase3.1-resumable-execution/hotpath-control-optimized.json)
