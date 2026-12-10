# Phase 3.1 — 执行热路径优化需求

## 1. 目标与范围

基于 core 分支 `71cba5c76d69d24188261f97394bbce0218f7c82` 独立实现一轮小范围内部性能优化，降低普通 Node 与 Map 的固定执行成本。Phase 3.1 的功能修复已具备进入最终验收的基础，本轮不增加功能、不改变既有设计，也不以消除全部 Phase 2 性能差距为强制目标。

参考[语义修复报告](../reports/REPORT-PHASE3.1-SEMANTICS-FOLLOWUP.md)及已归档的 Profiling 数据。独立实验分支 `perf/phase3.1-hotpath`（[a928a64](https://github.com/lilislight/autoagent-next/commit/a928a64b8ee4d301e42a8f5bf317b5753fa6a7eb)）提供了有价值的性能线索，但存在调度行为回归及重复逻辑，不直接合并或照搬其实现。

## 2. 优化方向

- **延迟构造 Unit 执行记录**：普通首次执行可使用轻量的局部信息，不必为每个 Unit 分配独立对象。真正需要保留挂起、待重试或续体进度时，再将必要逻辑状态保存至 RuntimeState。可同时优化普通 Node 和 Map，不规定具体数据结构。
- **减少执行调用层次**：检查 execute_segment 与 _invoke 的额外协程帧及重复固定成本，尽可能减少不必要的调用和分配。保持统一的 Handler 执行、Stream、异常分类和结果处理语义；不要通过复制有 Timeout / 无 Timeout 的执行逻辑来换取性能。
- **减少普通返回值的冗余检查**：对于可以确定不属于 awaitable、generator 或 async generator 的精确内置类型，可跳过不必要的 inspect 检查。其余返回值仍遵守原有检查、清理与业务契约；不得将自定义子类误判为内置值，或以精确类型判断替换原有 Suspension 的 isinstance 语义。

以上是待优化的成本来源，而非指定实现或必达性能指标。若某项收益不足以抵消复杂度，可不采用并报告原因。本轮不调整新 Node 的批量准备与统一准入边界，不引入独立同步/Inline Executor，不扩大到 Scheduler/Loop 等其他性能重构。

## 3. 必须保留的行为

遵守根目录 AGENTS.md、[DESIGN](../DESIGN.md) 及 [DECISIONS](../DECISIONS.md)，尤其 DEC-004、DEC-017。本轮以当前基线行为和已批准契约为边界，不借优化解决尚待设计确认的语义问题。

- Map 每个合法 Unit 只准入一次（显式 Retry 除外），输出保持输入顺序；并发容量、pending、Retry、Suspend/Resume、暂停及失败清理不变。保持唯一的 Unit 索引推进逻辑，避免 eager Task Factory 下重复消费或访问已释放数据。
- 保留批量 Node 准备、现有准入及 FailurePolicy 行为；不把新 Node 提前直接提交而改变 InputMapping 失败、空 Map 结算或已有 runnable 工作的处理边界。
- 保留 RuntimeAPI 的按需创建、每 Segment 身份、Task 隔离、合法嵌套调用及无 Continuation 时的访问能力。
- 保留当前累计 Attempt Timeout、Backoff、错误优先级、Retry、Stream 清理及最终校验边界；Core 缺陷仍按原语义传播，不将业务异常与内核错误混淆。
- 保留实际消费者决定的数据所有权与释放规则、已提交结果、稳定边界快照，以及跨稳定边界所需的完整逻辑执行进度。不得引入新限制或修改公共 API。

## 4. 验证与交付

- 保留已有行为测试；按功能补充有实际覆盖价值的回归，包括 eager Task Factory 下普通 Map 与聚合 Map 的逐项执行、正常/挂起/重试混合负载、Timeout 与无 Timeout 的一致执行语义及特殊返回值处理。测试不强制不必要的内部对象身份或调度实现。
- 完成相关针对性测试、Core 全量与隔离测试及相关 lint/format 检查；在本轮最终交付时验证一次即可，无须每个微小改动都运行全量验证或构建。
- 使用现有 Benchmark，在同一环境、相同工作负载和参数下对比 Phase 2 `18567ff`、Phase 3.1 `71cba5c` 与最终候选版。合理重复或交替测量以减少噪声；区分普通执行、Map、挂起恢复与数据驻存。记录实际收益、回退及测量局限，不将不同机器的数据直接相抵，也不将 cProfile 自耗时视为可全部消除的耗时。
- 新脚本及原始数据放入 `benchmarks/phase3.1-resumable-execution/`，必要时记录各基线对应的脚本版本；保留已有测量，不覆盖历史。中文实现和验证报告放入 `docs/reports/`。
- 优化完成后停止扩大范围，交由 Review Agent 审查。没有明确性能收益的额外复杂度不应保留；允许报告合理的剩余性能成本。Coding Agent 不修改 Requirements、Reviews、DESIGN、DECISIONS、ROADMAP 或验收状态。
