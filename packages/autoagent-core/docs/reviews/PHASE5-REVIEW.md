# Phase 5 — SubWorkflow 审查与验收

## 1. 对象与结论

审查对象 `core-simplification@1aaedb1d97702a63674b8805f0163e229335b9a5`，生产源码树 `8525090d5a7994060d4585c8ec86a4d31ae374a7`，需求基线 `2b87944cd0f36a6d2685a862036472956d6f3287`。对照 [PHASE5](../requirements/PHASE5.md)、DESIGN §4.3、DEC-035、V2 固定实现及测试。

负责人于 2026-12-11 确认验收。实现整体符合编译期展开方向，不新增 Runtime 执行类型、Scope、子 Invocation 或恢复状态。生产代码净增 249 行，主要为 194 行 expansion。Review 核对源码差异、新增测试、原始基准及生产源码树，未独立执行测试或复现下述端点回退场景。

## 2. 功能与证据

- 显式栈展开、祖先链递归检测、复用、嵌套、结构边界选择、入口可达裁剪及其他可达出口保留；无隐式聚合屏障。
- Node/Edge 全局路径、局部 Hook 标识、Context 共享、现有 Loop/Join/Map/Stream/Retry/Timeout、FailurePolicy 与 Event/Checkpoint 契约复用。Scheduler、Checkpoint、Codec、Event Recorder 未修改。
- 冲突入边使用 Node 级编译期固定全局键；测试覆盖全部及部分激活，其他 Node 保持局部键。原需求待确认文字本次同步为已确认规则。
- 实现方 [REPORT-PHASE5](../reports/REPORT-PHASE5.md) 报告新增 28 项，Core/workspace 733 passed，隔离无 Pydantic 728 passed/5 skipped，含 Pydantic 733 passed；相关 lint、Python format、diff check、构建通过。全仓 format 有既有 Markdown 代码块提示。跨进程恢复和弱引用释放测试已包含。

## 3. 性能

重新计算 33 项普通执行原始数据，中位数 +0.1502%，Off +0.4257%、Basic +1.6289%、Standard -0.1919%、Full -0.4531%。业务摘要和两类 Event 计数一致；RSS 142.40→142.03 MiB，2,000 轮驻存检查通过。Fanout 初测 +10.53%，交叉复测各 60 样本合并中位数 0.8954→0.89645 ms（+0.12%），未复现明显退化。1024 Node 专项，候选手工图/子图编译 4.31/9.86 ms，Off 执行 33.09/32.84 ms，Full 57.77/57.41 ms。无需继续优化一次性编译。证据见 [原始基准](../../benchmarks/phase5-subworkflow/)。

## 4. 边界与后续

- R1：expansion._endpoint 对无法在当前定义层及其展开范围解析的 ID 保留原始字符串，最终图可能解析到外层同名节点。V2 也有原始引用回退。此前 Review 归为语义待确认而非已确认 Bug；负责人随后确认验收，当前保持实现，不新增可见性限制或将未验证的跨层行为提升为正式公共承诺。尚未独立复现，未来有具体需求/缺陷时补充验证及明确契约。
- R2：incoming 冲突规则同步 PHASE5 §4、DESIGN 与 DEC-035，本次完成。
- 本次仅验收文档，不改源码、测试或分支结构。Core 计划内功能开发结束；下一步补充 Examples（具体清单另行确定），之后进入其他模块。延期功能不自动开启。
