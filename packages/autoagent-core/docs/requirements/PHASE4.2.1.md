# Phase 4.2.1 — Runtime Event 修复与性能优化

## 1. 目标

基于 Phase 4.2 实现 `1522c154cfab3abb80d80de3a6c5900805124d1c`，修复 Review 发现的问题，调查 Runtime Event 的真实开销来源，优先消除无必要的记录、采集和对象构造成本。

遵守 AGENTS.md 和 [Phase 4.2 需求](PHASE4.2.md)。本轮不重新设计 Runtime Event，不提前实现 User Event 或 Recovery。

## 2. 修复审查问题

以下问题具有源码依据，先构造针对性用例验证，再修复实际存在的缺陷。

- **R1 — 取消清理的状态一致性。** `RuntimeState.discard_execution()` 在清理过程中发送 NodeCancelled，此时部分 execution 已 abandon，但全局 Suspension 索引可能仍有效。验证 fail_fast 等清理路径中同步 Sink 调用 respond（含批量响应）是否暴露不一致状态、破坏原子接受。调整交付边界，不禁止原有合法控制操作。
- **R2 — 取消记录边界。** `_cleanup()` 先 discard_execution 再 cancel_tasks，可能导致 NodeCancelled 早于所属 OperatorCallCancelled，并遗漏取消清理耗时与日志开销。结合 R1 修正真实结算边界，保留既有清理及数据释放机制。覆盖显式/native cancellation、fail_fast、Map 同级失败、挂起及 eager Task Factory。
- **R3 — 原始异常传播。** `_run_slot()`、`_publish_boundary()` 的异常日志额外调用 str(exc)，诊断失败可能覆盖原始异常。验证并保护原始异常及控制信号传播，不扩大异常捕获范围，不吞掉 Core 缺陷。
- **R4 — 时间统计。** Retry queue 尽量复用实际调度时间基准；检查 event_overhead_ns 的明显遗漏、重复及归属错误（含嵌套同步交付）。不改变 Retry、Timeout、budget 语义，不为了统计精度引入复杂机制；披露统计范围与局限。

检查相关路径是否存在同类问题，保留既有有效行为及回归测试。

## 3. 性能调查与优化

先调查，再决定优化方向。当前低开销计数 Sink 的 50,000 Unit Map 耗时约为 Off 133 ms、Basic 133 ms、Standard 488 ms、Full 503 ms（两轮原始测量合并中位数）。Standard/Full 均生成 100,005 条 Event，而 Basic 仅 5 条。不能仅凭总耗时推断瓶颈。

### 3.1 定位成本

使用 profiling、隔离实验或其他可靠测量方法，回答：

- 各 Event Type 的实际数量、单条平均成本及累计成本；哪些类型最昂贵，哪些类型因频率高而占据主要开销？重点关注普通 OperatorCall Started/Completed、Node 和 Routing。
- 成本具体分布在哪里：时钟读取及 Timing、身份/Payload 组织、CallTrace 与在途元数据、Data 捕获/转换、Event 构造、Sink 调用、overhead 统计等。区分 Core 采集成本、外部 Sink 开销与业务执行时间，避免嵌套计时重复计算。
- 哪些信息或工作是重复、可推导、仅为日志实现便利而存在，或者实际诊断价值很低？评估删除、复用、简化的收益，以及对可观测性、执行语义和数据驻存的影响。

调查应提供可量化证据和主要瓶颈排序，不要求生产代码永久增加细粒度 profiling。

### 3.2 优化原则

优先实施不损失已确认记录语义的低风险优化，例如减少临时对象、重复字段组装、重复时钟读取、无用状态及不必要的转换；安全共享不可变值，按级别尽早跳过采集。具体实现由 Coding Agent 决定。

对于可省略的内部信息、无实际意义的可选字段或重复采集，可直接精简；若建议删除已确认的 Event、必需字段、改变 Level 覆盖或降低诊断能力，则在报告中列出具体建议、成本收益和影响，交负责人确认后再变更契约。允许提出精简设计的候选方案，但不擅自丢失已承诺的事实。

不强制 Standard 与 Full 拉开性能差距，不预设必须达到的性能指标。不得靠采样、延迟交付、自动降级、限制合法行为或增加历史驻存换取性能。

## 4. 验证与交付

- 补充针对性回归测试；运行 Core 全量、isolated/workspace 测试及相关 lint、format、build 验证，报告实际结果与未执行项。
- 使用同环境、同负载比较 Phase 4.1、`1522c15` 与修复候选。覆盖 Off/Basic/Standard/Full，至少包括普通链、Join、Loop、大 Map、Stream、大载荷；核对 Event 数量及内存驻存，区分低开销 Sink 与实际编码成本。优先复用 Phase 4.2 Benchmark，保存原始数据与 profiling 证据，不覆盖历史结果。
- 新增 `docs/reports/REPORT-PHASE4.2.1.md`，简明说明问题复现与修复、成本归因、已实施优化、前后性能及仍建议精简的记录信息。保存本轮测量至 `benchmarks/phase4.2-runtime-event/review-fixes/`。
- 提交并 push 到 core 分支，交 Review Agent 复审。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements 或 AGENTS.md，不自行验收。
