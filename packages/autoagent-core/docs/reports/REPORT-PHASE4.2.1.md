# Phase 4.2.1 — Runtime Event 修复与性能分析

## 审查修复

| 问题 | 在 `1522c15` 上的观察 | 修复 |
| --- | --- | --- |
| R1 清理期间响应 | fail-fast 的 `NodeCancelled` Sink 可看到已 abandon 节点的挂起 ID。单条回复触发 `AttributeError`，混合批次还会先移除部分等待项 | 先清理执行状态和公开、内部挂起索引，再交付取消事实。控制准入沿用原有规则，已失效 ID 按原契约被拒绝 |
| R2 取消结算 | 显式和原生取消均在 Handler 清理结束前发出 `NodeCancelled` | 没有活跃 slot 的节点在状态清理后结算，其余节点在所属最后一个 slot 退出时结算。已发生的 `OperatorCallCancelled` 及其交付开销计入 Node。其他节点仍在清理时，已结算的节点可以交付各自的取消事件 |
| R3 原始异常 | 内核异常的 `__str__` 抛出取消信号后，调用和终态诊断均可能覆盖原始异常 | 诊断从内置异常参数中提取安全字符串，附异常类型。原始异常对象仍交给 Drive 和已接受的 Control，附带诊断省略无法安全取得的消息。同样处理普通 Sink 异常的日志格式化 |
| R4 时间统计 | 按实际 event loop 时钟到期的重试，仍可能没有 queue 时间。部分采集和路由准备计入其他时间或遗漏 | 正延迟 Retry 的 queue 以实际入堆的 deadline 为起点。计入已量到的在途记录设置、响应元数据、路由准备和条件计时整理。同步嵌套交付只累计一次重叠时段，且不把内层交付计入外层 Node |

原版的定向审查用例出现 9 项失败。修复后的用例覆盖单条与批量响应、fail-fast 时同时存在挂起和活跃工作、显式与原生取消、Map 同级失败、普通与 eager Task Factory。Retry 和 Timeout 的实际调度及预算计算保持原路径。计时统计覆盖明确的采集窗口，间接 event loop 阻塞仍属于真实经过时间，Event 尚未发生的自身交付开销不计入自己的汇总。

### 最终复审修复

在 `642aaff` 上确认，`OperatorCallStarted` 已进入 Sink 后，交付抛出 `CancelledError` 或其他 `BaseException` 会使 `started_ns` 留空。两个取消场景缺少 `OperatorCallCancelled`，另一个异常场景缺少 `OperatorCallFailed`。Recorder 现在在交付的 `finally` 中用已有的交付结束时间记录调用标记，既有取消与失败路径据此发出一次配对事件。该时间点在 Sink 之后，确定性计时用例确认耗时只计入日志开销。

复核并测试了 `OperatorCallCompleted`、`OperatorCallSuspended`、Node 开始与完成，以及 Invocation 开始与终态的交付中断。调用和 Node 的已结算事件保持单次交付。原生 Drive 取消、slot 意外取消及其他 `BaseException` 沿用原有传播路径。

本次相关回归 216 项、Core 全量 524 项通过，均启用 `-W error::RuntimeWarning`。Ruff lint 和变更文件的格式检查通过。本次验证限于这些测试与检查，未重跑隔离 Core、workspace 全量、构建和 Benchmark。修复后源码树为 `15a9e5fd261a33e42ed308a32e2adba27c53fc59`，下文归档的性能数据仍对应原有源码树。

### Map 失败与取消原因复审

在 `9b5cae0` 上，三组定向测试共复现 5 项失败。Map Unit 不可重试失败时，事件 Sink 可以接受包含同一 Map 已待失效挂起的批次。修复后先放弃该 Map 的待执行工作，移除公开和内部挂起索引，并请求取消同级 slot，再交付 `OperatorCallFailed`。混合批次会整体被拒绝，独立分支仍可单独接受响应和继续执行。

从 running、paused 或 suspended 显式取消时，`NodeCancelled.reason` 均为 `invocation_cancelled`。fail-fast 清理期间观察到原生 Drive 取消后，尚未结算的 Node 按取消时的 Invocation 状态记录原因。此前已交付的 `invocation_abandoned` 事件保持原样，已确认的业务失败仍保留在结果中。Invocation 终态继续通过 `cancel` 和 `native_cancellation` 区分两种取消入口。

三组定向回归 13 项、相关控制与驻存回归 181 项、Core 全量 529 项通过，均启用 `-W error::RuntimeWarning`。Ruff lint 与变更文件格式检查通过。本次未重跑隔离 Core、workspace 全量、构建和 Benchmark。修复后源码树为 `54b6c26f594ee19fc490e55f1ad6116eb08b8a2f`，历史测量继续对应原有源码树。

## 成本定位

使用 10,000 Unit、容量 16 的 Map 和 1,000 节点链。普通计数 Sink 的端到端耗时独立于探针采集。另用 cProfile 记录函数独占时间，用交付探针按 Event Type 汇总开始采集至交付结束的区间，再扣除探针测得的 Sink 函数体。探针带固定成本，下表用于比较相同探针下的构成，不与端到端耗时求和。另有四种短 Workflow 的 50 轮样本，覆盖全部 24 种 Event 的次数、单条平均所需的原始分子及累计开销。

| 普通样本（Standard） | 每次事件数 | 原版平均 µs / 累计 ms | 候选平均 µs / 累计 ms |
| --- | ---: | ---: | ---: |
| Map Call Started | 10,000 | 3.455 / 34.55 | 2.743 / 27.43 |
| Map Call Completed | 10,000 | 3.405 / 34.05 | 2.679 / 26.79 |
| 链 Node Started | 1,000 | 4.178 / 4.18 | 3.987 / 3.99 |
| 链 Node Completed | 1,000 | 3.868 / 3.87 | 3.515 / 3.52 |
| 链 Routing Resolved | 999 | 3.890 / 3.89 | 3.757 / 3.75 |

1. **高频 Call 两端的采集和交付框架是主要增量。** 原版 Map Standard 的 cProfile 中，20,005 次 Recorder `emit` 独占约 23.02 ms，Call 的 `start`、`end` 与 Node payload 包装三项独占合计约 44.30 ms。在低频样本中，原版 `InvocationCompleted`、`InputMapped` 和 `OutputBound` 单条分别约为 7.48、6.96 和 6.77 µs，频次远小于 Call。原版和候选的所有 24 种数据在生命周期分类型归档中。
2. **剩余固定成本集中于安全对象构造。** 原版隔离微测的 Event 与 Timing 构造约 700 ns 和 645 ns，二层身份字典与只读包装约 287 ns，扁平构造约 187 ns。单次单调时钟约 41 ns，绝对时间换算约 105 ns，低开销计数 Sink 约 145 ns。微测包含测试函数的调用基线约 21 ns。cProfile 将部分生成的 dataclass 构造器合并列出，隔离微测用于区分它们，避免重叠归因。
3. **业务快照和外部编码的影响随数据形状变化。** 5 万个整数 Map 上，原版 Full 比 Standard 多 12.13 ms，包含 Full 槽位快照及两端附上引用的增量，不能全归于深拷贝。16 MiB 中间输出的 Full 计数型 Sink 只共享已有值，委托外部 JSON Sink 则输出 50,335,699 B，append 内中位数约 108.94 ms。

## 已实施的无损优化

- Standard 和 Full 每个实际 slot 复用一份在途 Call 记录。普通新 Unit 直接使用节点已知的共同 Ready 时间。每个 Segment 构造一份只读身份，开始和普通结束共享它。只有 Stream 计数、错误、取消原因或挂起等附加事实需要新 payload。
- 复用同步交付完成的时钟读数作为调用执行起点。Recorder 直接计算嵌套归因，并按需包装 payload。Node 去除临时字典展开，Routing 延迟分配逐 Condition 计时字典，共享适用的只读调度结果。
- 保留所有 Event、字段与 Level 覆盖。继续精简时，可由负责人确认 Entry 的 `handler_name=None` 是否可变为缺省，以及可否为 Routing 的常见 DAG 情形提供更紧凑的公共表示。前者可由 Handler 类型推导，单独删除的收益有限。后者仍须保留判断与提交之分，不能套用于有失败、Join 和延迟边界选择的场景。冻结 Timing 对象仍是高频固定成本，替代公开表示前需评估字段访问、编码和兼容性。

## 三版本 Benchmark

在同一 Linux x86-64、Python 3.12.16、Pydantic 2.14.4 环境复用 Phase 4.2 脚本。三版按 Phase 4.1、Phase 4.2、候选顺序首测，再反序复测。每轮每个场景预热一次，记录五个计时样本。此表为首轮中位数，单位 ms。每格的箭头表示 Phase 4.2 到候选的变化。

| 工作负载 | 4.1 Off | Off | Basic | Standard | Full |
| --- | ---: | ---: | ---: | ---: | ---: |
| 同步链，2,000 节点 | 67.605 | 69.381 → 68.801 | 98.755 → 96.540 | 122.725 → 118.791 | 123.124 → 118.822 |
| 异步链，2,000 节点 | 72.107 | 73.771 → 73.455 | 103.668 → 100.557 | 128.745 → 123.666 | 130.251 → 124.294 |
| Join，2,000 支路 | 39.946 | 41.753 → 41.748 | 65.956 → 66.363 | 87.052 → 82.111 | 90.908 → 83.338 |
| Loop，2,000 轮 | 167.626 | 170.965 → 169.335 | 202.695 → 200.119 | 233.869 → 229.278 | 233.518 → 229.617 |
| Map，50,000 Unit | 131.050 | 134.108 → 136.213 | 134.242 → 134.011 | 491.958 → 410.799 | 504.088 → 424.308 |
| Stream，100,000 Chunk | 115.328 | 116.402 → 116.286 | 116.779 → 116.533 | 122.709 → 122.002 | 122.854 → 123.148 |
| 16 MiB 中间输出 | 0.860 | 0.869 → 0.889 | 0.905 → 0.891 | 0.920 → 0.924 | 1.119 → 0.907 |

两轮大 Map 的 Standard 耗时减少 16.5%–17.3%，Full 耗时减少 15.8%–17.1%。Off 相对原版在慢 1.57% 到快 0.33% 间波动，相对 Phase 4.1 慢 0.26%–3.94%。Basic 相对原版持平。两版在全部 44 项配置的事件计数一致。Map 的 Off、Basic、Standard、Full 分别是 0、5、100,005、100,005 条 Event，Stream 分别是 0、5、7、7 条。大 Map 候选的计数型 Sink 峰值为 1,263,077–1,265,717 B，终态活跃分配为 592 B，与原版终态一致。16 MiB 中间输出的 Full 编码在两版中均为 50,335,699 B，首轮 append 内耗时约 108.94 ms。故障 Sink 每 82 条失败 20 次，仍完成 Workflow。慢 Sink 的 append 用时与业务总时长单列于原始数据。

数值来自共享机器上的实测，进程调度和频率未固定。内存数据来自 `tracemalloc` 的独立运行，进程 RSS 和外部持久化容量未测量。已有大载荷、Map 输入、Stream Chunk 和停驻响应弱引用测试仍覆盖消费与清理路径。

## 验证与原始数据

| 验证 | 结果 |
| --- | --- |
| 相关交互、取消、驻存、Stream 与 Loop 测试 | 209 项通过 |
| Core 全量、隔离 Core、工作区全量，警告升级 `-W error::RuntimeWarning` | 各 517 项通过 |
| `uv run ruff check .` | 通过 |
| Core 源码、测试、Benchmark 与本报告格式 | 46 个文件通过 |
| 全仓格式 | 既有 DESIGN、Phase 4.2 需求与 Phase 3.1 Review 的代码块仍有三处差异 |
| `uv build --package autoagent-core` | sdist 与 wheel 构建成功 |

本轮源码身份均为 `packages/autoagent-core/src` 的 Git tree。Phase 4.1 为 `60b238f47b3a7547220eebaa2374cbc68dc4e73d`，`1522c15` 为 `663b7f025dbebdadc14acfaa3a33fdcf8a372acb`，仅修复版本为 `4bcf8fa84918304e5b45d626f7d4dac0c5c72336`，候选为 `06bff2e801f9354625591547b25406a82e899bee`。仅修复树可在原版源码目录用 `git apply --unidiff-zero` 应用归档补丁重建。

- [完整 Benchmark 脚本](../../benchmarks/phase4.2-runtime-event/run_events.py) · [本轮原始 Benchmark、分类型测量与仅修复补丁](../../benchmarks/phase4.2-runtime-event/review-fixes/)
- [成本探针](../../benchmarks/phase4.2-runtime-event/review-fixes/profile_events.py) · [24 种生命周期分类型探针](../../benchmarks/phase4.2-runtime-event/review-fixes/profile_lifecycle.py)
