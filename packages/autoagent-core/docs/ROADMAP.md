# AutoAgent Core — 开发路线图

## 1. 定位与维护

Core 是独立、AI-agnostic、可控制、可观测、面向未来可恢复的 Workflow 执行内核。完整当前契约见 [DESIGN.md](DESIGN.md)，设计原因见 [DECISIONS.md](DECISIONS.md)，本文件只描述里程碑目标、顺序、进度和验收依据。

仅 Plan Agent / Review Agent 在阶段设计、交付进度或验收状态有明确依据时更新；负责人确认后才标为已验收。Phase 编号只是开发里程碑，不是生产概念或 API。历史需求、报告、审查保留，不反复修改以匹配新设计。

本次核对远程 `core` 基线 `0cee21b3eed3ec9486a7b801ea1506b5f1f5f120`。源码仍处于 `a9591bf` 的 Phase 3.1 实现；负责人提及的最新修复尚未出现在该远程基线中，无法验证其交付情况。以下测试和 Benchmark 数字来自已提交报告，本次未重新运行。

## 2. 里程碑总览

| Phase | 名称 | 状态 |
| --- | --- | --- |
| 1 | Basic Execution Kernel | 已验收（与 Phase 2 形成最终基础基线） |
| 2 | Invocation Control | 已验收：18567ff |
| 3 | Runtime API & Interaction | 进行中 |
| 3.1 | Suspend & Resumable Execution | 已实现并有初始验证报告，修复/验收中 |
| 3 后续 | Inter-invocation Interaction（具体子阶段待定） | 待设计 |
| 4 | Event & State Recovery | 规划中 |
| 5 | Execution Extensibility | 规划中 |

## 3. Phase 1 — 基础执行内核

目标：定义、编译并正确执行一个内存 Workflow Invocation。

范围：Workflow、Node、Edge、Operator、Compiler/IR；DAG、Route、Join、合法可约 Loop；Map、Stream、Retry、Timeout、同步 Hooks；Context、ValueContract、所有权和实际消费者驻存；统一 asyncio 执行路径及 FailurePolicy。

历史：初步完成基线 `5452688d8c6a39b6d8bb517945c682e3574f2d86`。后续完善共享 Header 循环、统一执行路径、Typed DTO 数据处理、三种失败策略，最终与 Phase 2 一起在 `18567ffd8d5e88ac9a8f6870ee826eb17cef3da7` 验收。早期报告中的测试数量和 API 反映当时状态，不是当前测试结果。

资料：[基础报告](reports/REPORT.md) · [Phase 1.1](reports/REPORT-PHASE1.1.md) · [整合](reports/REPORT-CONSOLIDATION.md) · [数据处理](reports/REPORT-DATA-PROCESSING.md) · [失败策略](reports/REPORT-FAILURE-POLICY.md)。

## 4. Phase 2 — Invocation Control

目标：单个 Invocation 独立可控制与可观察，明确控制边界和执行状态/资源生命周期。

范围：独立 Invocation、构造输入、owning event loop、单一 caller drive、严格 Control Matrix、Pause/Cancel、FailurePolicy 交互、Native cancellation、累计终态 outputs/errors 及清理。

已验收基线：`18567ffd8d5e88ac9a8f6870ee826eb17cef3da7`。最终报告记录 full/isolated 各 308 tests、lint/format/build 通过，最后一次修复相对 `6fc98c0` 的 30 项 quick benchmark 中位耗时变化 +0.34%。验收不等于无后续 Bug。

历史变化：Phase 2 的 status-only API、Node 级 Pause、空 paused outputs/errors 与终态对象结果规则已由 Phase 3.1 替代；其余有效业务语义保留，不能因新功能而退化。

资料：[阶段需求](requirements/PHASE2.md) · [实现与验收报告](reports/REPORT-INVOCATION-CONTROL.md)。

## 5. Phase 3 — Runtime API & Interaction

目标：通过普通 Operator 的 Runtime API 提供最小可组合内核原语，建立 Invocation 的显式外部交互与协作基础，而非复用 V2 专用 System Command 执行体系。

### Phase 3.1 — Suspend & Resumable Execution

目标：完整的内存可恢复 Segment 执行、外部批量 Resume、安全暂停和统一观测。

范围：
- Attempt 内显式 Suspension 与命名 Continuation、RuntimeAPI、逻辑状态与物理执行资源分离。
- Segment 级 Pause、批量原子 Resume、自然 suspended、严格 Control Matrix。
- Map、Retry、Timeout、Stream、FailurePolicy 与挂起/恢复统一集成。
- RuntimeState、InvocationState、InvocationResult、累计成果、终态释放、最小必要驻存。

状态：源码基线 `a9591bf098008b38d8131f0909581364de863769` 实现主体完成。[初始验证报告](reports/REPORT-RESUMABLE-EXECUTION.md) 记录 full/isolated 各 329 tests、lint/format/build/queue example 通过，30 项 benchmark 相对 Phase 2 中位耗时增加 +13.28%。此为实现方报告，不等同于负责人正式验收。

验收工作：综合审查 R1–R8 与补充审查 S1–S6 的有效事项（后者覆盖被撤回的旧建议）。包括 Timeout/错误归类、数据驻存、调度结算、普通执行性能、Compiler 过严限制及语义/行为测试保留。未确认风险需通过证据关闭；不要求为消除审查项而改变已确认设计。最新修复及追加 Review 尚待远程核对和最终验收。

资料：[阶段需求](requirements/PHASE3.1.md) · [实现报告](reports/REPORT-RESUMABLE-EXECUTION.md) · [综合 Review](reviews/PHASE3.1-REVIEW.md) · [语义保护补充 Review](reviews/PHASE3.1-SEMANTICS-REVIEW.md)。

### Phase 3 后续 — Invocation 交互（待设计）

方向：在 Phase 3.1 可靠基线上讨论 Spawn、AwaitHandle、AwaitWorkflow、CheckStatus、外部执行/解析与跨 Invocation 协作。具体 API、身份/所有权关系、调用边界及子阶段编号待负责人确认。

不默认把 Signal、Mailbox、Timer、Select 或旧 V2 System Command 带进 Core；外部系统可根据 request 提交 Resume。先确认具体需求，再确定是否新增 Core 原语。

## 6. Phase 4 — Event & State Recovery（规划中）

目标：使执行在明确正确的逻辑边界上可观测、可记录和可重建。

待共同设计：
- Runtime Event / User Event；State Operation 或其他状态迁移表示及有序提交。
- 执行时间、调度等待、诊断及 trace 所需信息。
- Checkpoint、Replay、Recovery、Fork 的边界、外部副作用及未完成工作的处理。
- Load / Unload、数据驻存、可恢复状态表示、Workflow 版本兼容性及跨时钟域恢复。

Core 定义执行/恢复语义，外部提供持久存储和历史管理。不依赖任意 Python Coroutine/Task 恢复。事件和状态表示的关系、具体粒度、重放/恢复协议未确认；不直接继承 V2 实现。

## 7. Phase 5 — Execution Extensibility（规划中）

目标：扩展执行能力而不变成应用或基础设施平台。

方向：动态 Operator resolution/binding、静态 SubWorkflow 编译展开、必要且有实际需求的最小远程执行扩展。优先 Invocation 级跨 Worker Workflow 调用，节点级分布式调度属于更后续的考虑，不承诺在 Core 内实现。

## 8. 下一步

1. 获取 Coding Agent 的最新修复提交与报告，按两份 Review 验证 Phase 3.1 剩余问题及新设计语义约束。
2. 负责人确认验收后，更新 Phase 3.1 状态与基线；如 R1 等待对齐语义正式确认，同步 DESIGN、必要 DECISIONS 及活动需求。
3. 在已验收的可恢复执行模型上继续 Phase 3 后续交互设计。

Benchmark 历史目录整理为独立后续文档维护任务，本次不迁移或重跑历史脚本/结果。

[归档前 Roadmap（固定提交，含历史详细阶段描述）](https://github.com/lilislight/autoagent-next/blob/0cee21b3eed3ec9486a7b801ea1506b5f1f5f120/packages/autoagent-core/docs/ROADMAP.md)
