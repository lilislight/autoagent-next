# AutoAgent Core — 开发路线图

## 1. 定位与维护

Core 是独立、AI-agnostic、可控制、可观测、支持稳定边界显式恢复的 Workflow 执行内核。完整当前契约见 [DESIGN.md](DESIGN.md)，设计原因见 [DECISIONS.md](DECISIONS.md)，本文件只描述里程碑目标、顺序、进度和验收依据。

仅 Plan Agent / Review Agent 在阶段设计、交付进度或验收状态有明确依据时更新；负责人确认后才标为已验收。Phase 编号只是开发里程碑，不是生产概念或 API。历史需求、报告、审查保留，不反复修改以匹配新设计。

Phase 1–5 及后续维护均已验收。最新源码验收提交 `5fde2e5`（重入控制与 SubWorkflow 端点作用域修复，2026-12-27 负责人确认，生产源码树 `7da7c6791630ba669b1fb46f5004f72a321143d1`；此前 Invocation Runtime Bindings 验收提交 `0cdc526`）。2026-12-27 负责人授权本次维护修复合入 main，并由 agent-rebuild 与 host 通过 main 同步；core-dev 继续作为 Core 开发分支。Review 核对源码、测试与报告，未独立重跑完整测试或性能基准。

## 2. 里程碑总览

| Phase | 名称 | 状态 |
| --- | --- | --- |
| 1 | Basic Execution Kernel | 已验收（与 Phase 2 形成最终基础基线） |
| 2 | Invocation Control | 已验收：18567ff |
| 3 | Runtime API & Interaction | 已验收：4892ff6 |
| 3.1 | Suspend & Resumable Execution | 已验收：6de6b9a |
| 3.2 | Invocation Interaction | 已验收：4892ff6 |
| 4 | Event & State Recovery | Event、Core Simplification 及显式 Checkpoint/Load/Unload 已验收；历史恢复功能暂缓 |
| 4.1 | Node & Edge Settlement Semantics | 已验收：4c84005 |
| 4.2 | Runtime Event | 已验收：3cded05 |
| 4.2.1 | Runtime Event 修复与性能优化 | 已验收：3cded05 |
| 4.3 | User Event | 已验收：1c573ae |
| 4.3.1 | EventSink 统一、配置与审查修复 | 已验收：1c573ae |
| 4.3.2 | Live Context & Context Patch | 已验收：54b8926 |
| 4.3.3 | Native Data Model | 随综合最终版验收：e7389ed（原 4.3.3 缺陷已消除） |
| 4.3.4 | Data Ownership & Zero Defensive Copy | 已验收：e7389ed |
| 4.3.5 | Contract & Type System Simplification | 已验收：e7389ed |
| 4.3.6 | Defensive Logic Audit & Cleanup | 已验收：e7389ed |
| 4.4.0 | Recovery Prototype & Benchmark | 独立旧基线实验已交付；保留历史证据，不作为本阶段生产方案 |
| 4.4 | Checkpoint, Load/Unload & Serialization | 已验收：de6b4dc |
| 4.5 | Replay & Fork | 暂缓，不属于当前收尾范围 |
| 4.6 | Lifecycle & Stabilization | 暂不独立启动；必要集成验证纳入 Phase 5 验收，外部组合由上层验证 |
| 5 | Compile-time SubWorkflow | 已验收：1aaedb1（计划内功能开发结束） |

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

状态：**已验收**。初始实现 `a9591bf`，语义修复 `71cba5c`，最终性能优化及验收基线 [`6de6b9a`](https://github.com/lilislight/autoagent-next/commit/6de6b9aba882876ec1082cbc05834e4609f87150)，Core 源码树 `24bf9b23176120a47007e3d8b6efb55318ab2bb2`。

验收依据：R1–R8 与 S1–S6 的有效事项已完成审查；未发现新增阻塞性问题。最终优化保留统一执行及批量准入语义，采用 Unit 延迟构造与精确内置返回值检查优化，不采用收益不足的协程合并原型或实验分支直接准入方案。实现方报告 workspace/isolated 各 376 tests 通过，lint、Core 格式检查及构建通过；全仓 format 的两处历史 Markdown 代码块问题不阻塞验收。

性能：同环境 30 项负载、每项五次测量；相对 Phase 2 中位相对耗时 +2.31%，相对优化前 `71cba5c` 为 -2.10%。100K Map 三种负载相对 Phase 2 降低 3.88%–4.23%；普通链、并行 Invocation 仍有约 16%–17.5% 固定成本，固定循环约 +7.27%。指定驻存与恢复实验未发现明显退化。接受剩余性能成本，不再扩大本阶段优化范围。

资料：[阶段需求](requirements/PHASE3.1.md) · [性能需求](requirements/PHASE3.1-PERFORMANCE.md) · [初始实现](reports/REPORT-RESUMABLE-EXECUTION.md) · [综合 Review](reviews/PHASE3.1-REVIEW.md) · [补充 Review](reviews/PHASE3.1-SEMANTICS-REVIEW.md) · [语义修复](reports/REPORT-PHASE3.1-SEMANTICS-FOLLOWUP.md) · [最终优化报告](reports/REPORT-PHASE3.1-PERFORMANCE.md) · [验收测量索引](reports/BENCHMARK-INDEX.md)。历史需求与当前契约存在冲突时，以本次验收对齐后的 DESIGN 为准。

### Phase 3.2 — Invocation Interaction

目标：完善单 Invocation 的外部响应与实时只读观察，验证 Core API 可组合实现外部交互，不引入跨 Invocation 管理。

范围：新增 respond（仅接受响应，不启动 drive 或等待结算），保留 resume，允许 suspended 上显式 run；新增 watch，通知公开 Result 变化；保留待消费响应的稳定逻辑进度及调用方 drive 所有权。

状态：**已验收，Phase 3 结束**。初始实现 `da026f4`；最终修复及源码验收基线 [`4892ff6`](https://github.com/lilislight/autoagent-next/commit/4892ff66e971eb66c59f6baa20a2b15babdcaddf)，Core 源码树 `21aa14f59ccab28f92d6d1dbc1f89c610e13bf9b`。

验收依据：Respond/Resume 共用原子接受路径、停驻响应及 suspended Run、四类公开 Observation 通知符合已批准契约。首次 Drive 前的异 loop Watch 不再破坏合法控制执行；异 loop 观察不属于支持范围，外部需在原 loop 取消等待，不新增跨 loop 通信或由 Watch 绑定 drive 所有权。running 发布纳入异常清理。实现方报告原候选 Core/workspace/isolated 各 391 tests、构建及 lint 通过；最终小修复后定向 52、Core 全量 394 tests 通过，lint/相关格式检查通过。最终修复未重复执行全量 workspace/isolated、构建和性能矩阵。

性能：原始候选 `da026f4` 相对 `6de6b9a` 同环境两轮 30 项负载的逐项相对耗时中位数分别 +0.13%、+0.85%；接受小幅成本。Watch + Respond 的并行交互验证无轮询和每批 Resume 等待 Task，16 MiB 待消费响应正确保留并在消费/取消后释放；慢观察者未积累历史。原始测量与最终源码树区分，最终修复无新的性能测量。

Spawn、Await、CheckStatus、Signal/Mailbox、Timer/Select 与父子关系由外部实现，Web Prototype 不在 Core 本阶段交付范围。

资料：[Phase 3.2 需求](requirements/PHASE3.2.md) · [实现及修复报告](reports/REPORT-PHASE3.2.md) · [Benchmark 索引](reports/BENCHMARK-INDEX.md) · [DESIGN](DESIGN.md) · [DEC-019–021](DECISIONS.md#dec-019--响应接受与执行驱动解耦保留-resume)。

## 6. Phase 4 — Event & State Recovery

目标：使执行在明确正确的逻辑边界上可观测、可记录和可重建。

Runtime Event、执行时间和 trace、User Event 与 Phase 4.4 已验收。Phase 4.4 仅提供非终态稳定边界的显式 Checkpoint/Load/Unload 与统一 JSON Serialization，保存最小逻辑状态及 Segment 级执行进度，外部负责存储与生命周期协调。运行中记录、统一 Commit Point 与历史重建延期，不依赖 Runtime Event 历史恢复。

### Phase 4.1 — Node & Edge Settlement Semantics

在 Runtime Event 实现前修正已有执行语义：Node 业务完成与 Edge/调度结算独立，Condition 失败归属 Edge，不回退 Source Node 完成；按既有 FailurePolicy 结算独立 Edge 结果，continue_running_branch 允许同源成功且依赖合法的后继继续；保持 Join/Loop 调度规则和数据驻存机制。无需新增事件系统、恢复机制或新的执行控制。

状态：**已验收（负责人确认）**。基线 `4892ff6`，混合出边需求 `f9e4875`，最终验收提交 [`4c84005`](https://github.com/lilislight/autoagent-next/commit/4c84005eab623511b5075eff570bf9a7f03b8292)，Core 源码树 `60b238f47b3a7547220eebaa2374cbc68dc4e73d`。

验收依据：Node 完成与 Edge failure 独立、三种 FailurePolicy、混合出边、Join、Loop、Scope 清理及数据释放通过源码与测试审查。R1 混合失败顺序风险由实现方在旧版复现（三个漏报用例），最终修复保留成功边界 ID 和 Condition failure 来源，避免首次失败类型决定冲突校验；不保留业务载荷。最终报告 Core 全量 467、Loop 79 tests 通过，lint、Python 格式及 diff 检查通过；此前版本 workspace/isolated 各 457、build 通过。最终小修复未重跑 workspace/isolated/build 或 Benchmark。Review Agent 未独立执行上述测试。

性能：最终小修复之前的 `a4e0244` 对比 `4892ff6`，同环境 quick 矩阵四批，每项每侧 18 样本；Review Agent 从原始 JSON 重算 30 项逐项相对耗时中位数 -0.69%，22 项降低，驻存样例无明显退化。接受该证据及最终失败路径修复范围，不把历史测量写成最终源码实测。

资料：[Phase 4.1 需求](requirements/PHASE4.1.md) · [实现与 R1 修复报告](reports/REPORT-PHASE4.1.md) · [Benchmark 索引](reports/BENCHMARK-INDEX.md) · [DEC-022](DECISIONS.md#dec-022--node-完成与-edge调度结算语义分离)。

### Phase 4.2 — Runtime Event

目标：在已验收的直接执行及逻辑结算边界上提供可选、独立的 Runtime Event 日志。范围：Basic/Standard/Full、24 种 Event（Basic 17 种）、公共结构与 Timing/Payload/Data、同步 Sink 交付与异常隔离、按级别采集、数据所有权及性能验证。不提前实现 User Event 或 Recovery。

状态：**已验收（负责人确认）**。基线 `4c84005`，初版 `1522c15`，最终验收提交 [`3cded05`](https://github.com/lilislight/autoagent-next/commit/3cded05c08249308692c7c323a3e10eb76d4529a)，Core 源码树 `54b6c26f594ee19fc490e55f1ad6116eb08b8a2f`。验收要求见 [Phase 4.2 需求](requirements/PHASE4.2.md) · [实现报告](reports/REPORT-PHASE4.2.md) · [DEC-023](DECISIONS.md#dec-023--runtime-event-是分级即时交付的独立执行日志)。

#### Phase 4.2.1 — 修复与性能优化

状态：**已验收，Phase 4.2 结束**。以 `1522c15` 为基线修复 R1–R4，调查各 Event 成本，复用 slot 级 CallTrace 与不可变身份，减少重复构造。性能候选 `642aaff`；后续 `9b5cae0` 修复 Started 交付中断，`3cded05` 修复 Map 失败时挂起失效与交付顺序、取消原因一致性。未删除已确认的 Event 或字段。

验收证据：最终实现方报告定向 13、相关控制/驻存 181、Core 全量 529 tests 通过，lint/变更文件格式检查通过；此前 `642aaff` 报告 Core/workspace/isolated 各 517、build 通过。最终两次小修复未重跑 workspace/isolated、build 或 Benchmark；Review Agent 未独立运行测试。最终接受基于源码差异、针对性测试、已有性能证据及变更范围。

性能：`642aaff` 源码树 `06bff2e801f9354625591547b25406a82e899bee`，三版本正反两轮各五个样本；Review Agent 重算 50K Map Standard 489.99→406.60 ms（-17.02%）、Full 504.08→421.39 ms（-16.40%），Off 133.65→134.36 ms，Basic 133.64→133.94 ms，Event 数量不变。接受当前成本，不继续扩大优化范围；不将前一候选的测量标成最终源码实测。

资料：[Phase 4.2.1 需求](requirements/PHASE4.2.1.md) · [修复与性能报告](reports/REPORT-PHASE4.2.1.md) · [Benchmark 索引](reports/BENCHMARK-INDEX.md)。

补充：7c5eeeeb 新增可选 LoggingRuntimeEventSink、测试与示例。源码审查确认保持 Off 和原有交付路径，未独立运行测试。

### Phase 4.3 — User Event

目标：独立业务/UI 事件。Node 分阶段绑定 Mapper，覆盖 Chunk、Call Output、Node Output、挂起/响应与最终 Node 错误，仅提供当前结果及身份，不提供原始 Input 或完整 Invocation Context，不设计持久化。

状态：**已验收（负责人确认，含 Phase 4.3.1）**。实现基线 7c5eeeeb（含 LoggingRuntimeEventSink），候选 d0d0098。实现方报告 workspace/isolated 各 572 tests 通过，Off 相对基线变化 −0.17% 至 +1.20%；Review Agent 核对源码与报告，未独立执行测试。初版审查发现的响应唤醒、异常隔离及 Stream 路径一致性问题已在 Phase 4.3.1 中处理，最终验收以该阶段基线为准。资料：[Phase 4.3 需求](requirements/PHASE4.3.md) · [实现报告](reports/REPORT-PHASE4.3.md)。

#### Phase 4.3.1 — EventSink 统一、配置与审查修复

状态：**已验收（负责人于 2026-12-08 确认），Phase 4.3 结束**。基线 `d0d0098`，最终源码验收提交 [`1c573ae`](https://github.com/lilislight/autoagent-next/commit/1c573ae44df43a956c94ef61d0cc4348b7de6161)。统一 EventSink（独立开关、两种 append、可选 LoggingEventSink），以 UserEvents 配置对象替代字典，保留两类 Event 独立采集及语义。

验收依据：R1–R5 已完成针对性修复及源码审查，未发现新增阻塞性问题。实现方报告 Core 全量、隔离及 workspace 各 676 tests 通过（RuntimeWarning 视为错误），Ruff lint、变更文件格式检查及 sdist/wheel 构建通过。Review Agent 未独立运行测试；最终修复未重跑全仓格式检查和 Benchmark。Sink 签名校验默认追踪 `__wrapped__`，对实际可接受 Event 但装饰器元数据签名不一致的同步适配函数可能误拒绝，列为低优先级非阻塞事项，不扩大本阶段修复范围。

性能：前一候选相对 `d0d0098` 的主要 Off 工作负载耗时变化为 −0.05% 至 +0.66%，事件数量一致，Python 分配峰值及 GC 后驻存无明显退化；部分 Stream 启用配置有小幅开销上升。接受已有证据与最终修复范围，不将前一候选的测量视为最终提交实测，不单独开启性能优化阶段。

资料：[Phase 4.3.1 需求](requirements/PHASE4.3.1.md) · [实现及 R1–R5 修复报告](reports/REPORT-PHASE4.3.1.md) · DEC-025。

### Core Simplification — Phase 4.3.2–4.3.6

负责人已确认新数据模型原则，目标契约见 DESIGN §2.1/§11、DEC-027–029。此前 Native Value 原型 C 方向获认可，但实验分支仅供参考，不直接合并。从历史 core 基线重新实现；4.3.2、4.3.3 独立审查后，负责人授权剩余阶段连续实施、统一验收。具体需求、清理清单、迁移边界与验证见 [分阶段需求](requirements/PHASE4.3.2-4.3.6.md)。

- **4.3.2 — Live Context & Context Patch**：消除历史版本及递归 COW；OutputBinding 只返回原子 Set/Delete Patch；保留现阶段其他业务数据校验与隔离。
- **4.3.3 — Native Data Model**：删除三种业务 Frozen 包装；正常 Python/Pydantic 行为；暂保留旧验证与所有权隔离，独立比较表示成本。
- **4.3.4 — Data Ownership & Zero Defensive Copy**：全链路语义只读、所有权转移；保留必要框架结构复制，稳定 Result/Event 与数据释放。
- **4.3.5 — Contract & Type System Simplification**：去除 ValueContract、业务校验/类型白名单/兼容性判断及执行层 Codec，保留调用协议、类型元数据；不建设 Recovery Codec。
- **4.3.6 — Defensive Logic Audit & Cleanup**：全 Core 防御性逻辑、公开导出/依赖、测试和遗留路径清理；最终功能、性能和集成验证。

**状态：已验收（负责人确认，2026-12-10），Core Simplification 结束。** 4.3.2 修复基线 `54b8926`；4.3.3 初版 `f80908b` 中 Pydantic 捕获隔离问题随旧捕获机制彻底删除而消除，不独立宣称旧版本无缺陷。综合实现 `f46ae4f`，最终功能修复 `f4d47bf`，最终交付 `e7389ed`（含 Examples 修复）；生产源码树 `cd63a6eae8f82cf5bead0d1ee100e2b08111a280`。保留当前 OperatorContract 公开 API；普通函数的 Stream 返回注解内部若含未解析类型，仍可能无法识别流式身份，记录为非阻塞限制，不为此引入复杂类型解析系统。

验收依据：实现方报告最终功能版 Core/workspace 各 669 tests、隔离包无 Pydantic 664 passed / 5 skipped、含 Pydantic 669 passed；lint、变更范围格式检查及构建通过。最后 Examples 提交不修改生产源码，实际运行两个示例输出 8、42，lint/format 通过（实现方报告）；未重复运行完整测试/Benchmark。Review Agent 核对源码、测试与原始测量，未独立执行测试套件或示例。全仓 format 的历史文档代码块提示仍为非阻塞事项。

性能：v2 四版本统一 Benchmark，33/33 项耗时中位数下降，验证摘要及 Runtime/User Event 计数一致。Review Agent 重算相对 4.3.1 降幅中位数 74.26%，相对 4.3.3 为 66.43%；峰值 RSS 204.16→142.34 MiB，2,000 轮驻存检查无历史对象残留。源码 7,180→6,285 行（-895 / -12.47%），运行时第三方依赖 2→0。性能来自所有权与业务数据契约简化，不等价于所有 Agent 端到端提速；测量基线为功能提交 `f4d47bf`，最终 Examples 与验收文档不改变生产源码。

资料：[综合报告](reports/REPORT-CORE-SIMPLIFICATION.md) · [最终修复需求](reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md) · [v2 Benchmark 原始数据](../benchmarks/core-simplification/) · DEC-027–030。

### Phase 4.4 — Checkpoint, Load/Unload & Serialization

状态：**已验收（负责人确认，2026-12-11），Phase 4.4 结束**。需求基线 `d3a8b36`，初始实现 `0a03f19`，最终修复及源码验收提交 [`de6b4dc`](https://github.com/lilislight/autoagent-next/commit/de6b4dc6183189da7c2c3f6a552379a1bfb93e3a)，生产源码树 `7fec57128492bedb7adef97d837d7bbbc87944ca`。仅支持 created/paused/suspended 稳定边界外部主动 JSON Checkpoint、全部运行状态卸载、恢复原 Invocation；统一默认及用户扩展 Codec，Runtime/User Event 按需 JSON 编解码；保留现有执行、事件、资源释放与时间语义。Workflow ID + Version；不支持终态或运行中 Checkpoint。不新增管理 Event、Commit Point/Sequence、State Operation、自动持久化或容灾。

验收依据：R1–R3 已完成修复及复审。合法注册的 Map list 子类可恢复；允许合法冗余 Runnable 提示，仍检查缺失的真实待执行工作；Event 降级后失效 parked Timing 在消费/结算时释放。实现方报告新增 8 个回归（旧版 6 个预期失败、2 个对照通过），Checkpoint 定向 23、Core/workspace 各 705 passed，隔离无 Pydantic 700 passed / 5 skipped、含 Pydantic 705 passed；lint、Core Python 格式、diff check 及构建通过。Review Agent 核对源码差异、测试和原始数据，未独立运行测试、复现或 Benchmark。

性能：初始实现相对 `d3a8b36` 的 33 项负载逐项相对耗时中位数 -0.38%，Off +0.19%；最终修复相对 `0a03f19` 的另一轮同环境对照中位数 +0.19%，Off +0.23%，业务摘要和两类 Event 数量逐项一致。最终修复组峰值 RSS 142.04→141.94 MiB；首轮 Chain 2K +14.60% 的变化在交叉复测（每版本 20 个样本）降为 +0.25%（64.43→64.59 ms）。两组 2,000 轮常规驻存检查通过，Full→Off/Basic 的专项回归在下次 Checkpoint 前验证 Unit queue 161→1、Node timing 2→1。初始版本专项 Checkpoint 测量（5,000 × 1 KiB，JSON 7.74 MiB）：创建 99.59 ms、Load 118.90 ms、Unload 0.856 ms，净释放 Python 内存 8.53 MiB；最终修复未重新测量该专项，不能视为最终版本的直接实测值。接受普通执行与主动 JSON Checkpoint 成本，不再扩大优化范围。

资料：[Phase 4.4 需求](requirements/PHASE4.4.md) · [初始实现报告](reports/REPORT-PHASE4.4.md) · [Review 与最终验收](reviews/PHASE4.4-REVIEW.md) · [修复报告](reports/REPORT-PHASE4.4-REVIEW-FIX.md) · [原始 Benchmark](../benchmarks/phase4.4-stable-checkpoint/) · DESIGN §12.4 · DEC-031–032。

#### Phase 4.4.0 — Recovery Prototype & Benchmark（历史独立实验）

旧基线独立分支 `core-recovery-prototype` 已交付，核对的最终提交 [395c68c](https://github.com/lilislight/autoagent-next/commit/395c68c646cdbfff9f2f6053dde496af013f6a77)。旧原型比较 Full Snapshot、State Operation、Hybrid，验证了其恢复可行性与性能取舍；Review Agent 核对报告、源码与原始数据，未独立运行实验。该方案不进入当前 Phase 4.4，不要求重新执行三模式选型，不直接合并或移植旧实现。

资料：[原型需求（历史）](requirements/PHASE4.4.0.md) · [实验报告（固定提交）](https://github.com/lilislight/autoagent-next/blob/395c68c646cdbfff9f2f6053dde496af013f6a77/packages/autoagent-core/docs/reports/REPORT-PHASE4.4.0.md) · DEC-026（历史）。

### Phase 4.5 — Replay & Fork（暂缓）

State Operation、运行中 Checkpoint、统一 Commit Point、历史重建及 Fork 暂缓，不作为本轮 Core 收尾前提。仅在上层实际需求明确后重新讨论，不预建接口、数据结构或记录基础设施。基于现有 Checkpoint 的 Fork 可独立评估，不必绑定 State Operation。

### Phase 4.6 — Lifecycle & Stabilization（暂不独立启动）

Phase 4.4 已提供稳定边界的 Checkpoint/Load/Unload 与跨进程验证。剩余必要的功能回归、组合正确性、资源释放及性能验证纳入 Phase 5 的交付和最终验收，不再单独规划一轮泛化 Runtime 架构开发。真实多 Invocation 管理、跨 Worker 调度、消息传递及恢复策略由后续外部模块验证与实现。

## 7. Phase 5 — Compile-time SubWorkflow（最后一项计划内 Core 功能开发）

负责人于 2026-12-11 进一步收敛范围：暂缓动态 Operator Resolver/Binding，不再作为当前开发里程碑，不预建解析接口、绑定状态、反馈机制或恢复设施。普通 Operator 内部的业务动态选择仍由开发者自行实现，不改变现有契约。仅保留编译期 SubWorkflow，完成详细设计、实现、审查及负责人验收后，Core 暂时进入稳定维护阶段，开发重点转入其他模块。

目标：提高 Workflow 定义阶段的组合与复用便利性。SubWorkflow 作为静态定义层概念，由 Compiler 展开到同一 WorkflowIR 的普通 Node/Edge 中；Runtime 不新增 SubWorkflow 执行类型、不创建独立 Invocation，共用原 Invocation 的 Context、调度及状态管理。支持嵌套及同一个 SubWorkflow 的多次复用作为设计目标。

状态：**负责人已验收（2026-12-11），源码基线 1aaedb1。** 以 V2 固定提交的 SubWorkflow 实现及测试为参考，保留边界选择、入口可达裁剪、出口连接、命名空间、嵌套复用和 Hook 局部身份，适配当前 Core。资料：[Phase 5 需求](requirements/PHASE5.md) · DESIGN §4.3 · DEC-035 · [实现报告](reports/REPORT-PHASE5.md) · [验收审查](reviews/PHASE5-REVIEW.md)。

Spawn/Await Workflow、跨 Invocation 关系、跨 Worker 调度、Session、持久化协调等继续由外部模块组合，不属于静态 SubWorkflow，也不进入 Phase 5 Core 功能范围。

### Phase 5 验收与 Core 收尾

负责人于 2026-12-11 确认验收。实现方报告新增 28 项测试，Core/workspace 各 733 passed，隔离无 Pydantic 728 passed/5 skipped、含 Pydantic 733 passed，lint、相关 Python format、构建通过。Review 核对源码、测试及原始基准；33 项普通执行耗时变化中位数 +0.15%，业务摘要与事件数量一致，专项已编译执行性能与手工图接近。Review 未独立运行测试或复现端点回退边界。局部 incoming 键冲突已按编译期固定全局键规则实现并同步需求。端点回退保持当前实现，不把未确认的跨层引用细节扩展为新契约，详见验收审查。

## 8. 下一步

Phase 1–5 的计划内功能开发已结束，Core 进入稳定维护阶段。负责人决定暂不补充 Examples。基于 [原始全模块审查](reviews/CORE-FULL-MODULE-REVIEW.md) 与 [实际复现报告](reports/REPORT-CORE-FULL-MODULE-REPRODUCTION.md)，开展 [Core Correctness Fix](requirements/CORE-CORRECTNESS-FIX.md)：修复 10 个已确认缺陷、按既有 FailurePolicy 核对 R4，R7/R13 保持现状（DEC-036）。维护修复已于 2026-12-11 经负责人验收，R4 保持父 Scope 独立直接出边语义。源码基线 `d4d6da8`；[实现报告](reports/REPORT-CORE-CORRECTNESS-FIX.md) · [最终验收](reviews/CORE-CORRECTNESS-FIX-ACCEPTANCE.md)。不新设 Phase，不扩展功能。下一步建议将已验收 Core 同步至主分支及 Agent 开发分支，验证集成后继续 Agent 模块；分支合并另经授权。动态 Operator、State Operation、Replay/Fork 等继续延期，外部 Invocation 管理与跨 Worker 协调仍不属于 Core。旧 `core` 和独立原型等历史分支继续保留；本次验收不合并或删除分支。

[归档前 Roadmap（固定提交，含历史详细阶段描述）](https://github.com/lilislight/autoagent-next/blob/0cee21b3eed3ec9486a7b801ea1506b5f1f5f120/packages/autoagent-core/docs/ROADMAP.md)

### User Event Simplification（定向维护）

**状态：已验收，源码基线 `518fed6`，生产源码树 `74e915a661b8d49068db6dc1bf6935be16dd42e0`。** 基于 `3d3dcffc88be571a520f7c4ceed18a9bc721c50d`，面向 Host 与业务 UI 简化 UserEventSpec / UserEvent，保留 Mapper Context、触发及执行语义。范围与验收标准见 [维护需求](requirements/USER-EVENT-SIMPLIFICATION.md)，设计见 DESIGN §12.3、DEC-037。不新设 Phase；保留既有验收记录。实现方报告 Core/workspace 各 819 tests 通过，隔离无 Pydantic 814 passed/5 skipped，含 Pydantic 819 passed；Review 未独立运行测试。两轮 Map/User 耗时降低 15.20%、13.85%，Stream Chunk/User 降低 14.75%、13.73%。详见 [实现报告](reports/REPORT-USER-EVENT-SIMPLIFICATION.md) 和 [验收审查](reviews/USER-EVENT-SIMPLIFICATION-ACCEPTANCE.md)。负责人授权合并 main，Host 与 Agent 仅通过 main 同步已验收 Core 变更。

### Core External Interface Simplification（定向维护）

**状态：已验收（负责人于 2026-12-13 确认）。** 最终源码 `08b1f077ba384cc2bf8a87bf596bff8fe36a0929`，生产源码树 `95dd3d50c355d5ee1d1e04a58f5539b1317d8c5f`。基线 main `e85a0dce73f586b83d3f0740a790d8297c6baae4`；开发分支 `core-external-interface`。删除 Core Codec、EventSink、LoggingEventSink，改为原生 Checkpoint、原生 Event 和独立同步 Handler；不引入新的恢复功能，不改变已验收执行语义。当前契约见 DESIGN §12.2–12.4、DEC-038、[Core External Interface Simplification](requirements/CORE-EXTERNAL-INTERFACE.md)。R1/R2 缺失必要 Input 恢复校验已修复，共享 Runtime 挂起输入保留规则，保持合法释放语义。实现方报告基线复现 17 失败、13 合法对照通过，修复后 30 定向、160 相关回归、Core/workspace 各 826 passed，隔离无 Pydantic 821 passed/5 skipped、含 Pydantic 826 passed，lint、变更文件格式、diff、构建通过；全仓 Markdown 代码块格式差异 9 份。初版 33 项执行相对耗时中位数 +0.63%、Off −0.03%，业务摘要与 Event 数量一致；原生 Checkpoint 与旧 JSON 成本边界不同，最终修复未重新测量。详见 [实现报告](reports/REPORT-CORE-EXTERNAL-INTERFACE.md)、[修复报告](reports/REPORT-CORE-EXTERNAL-INTERFACE-REVIEW-FIX.md)、[最终验收](reviews/CORE-EXTERNAL-INTERFACE-ACCEPTANCE.md)。负责人授权合入 main，后续 Core 在 core-dev 开发，Host / Agent 仍通过 main 同步，不在本次合并内迁移其他包。

### Core Timing Correctness（跨平台定向维护）

**状态：已验收（2026-12-14 负责人确认）。** 基线 `eca12dd941381ff78f6e52a8b0f382b7534ce904`，开发分支 `core-dev`，最终源码 `39592d1a81343cd89e3eaf6c136bd18272443a36`，生产源码树 `ce0bbb4cd11202c4ffc91ad71bb59602266cdf7b`。统一高精度实际计时与期限判断，修复 C1–C3、Retry/Checkpoint 计时和 R1 异步资源清理入口；不扩展功能，不改变公开 API/Checkpoint 格式或执行模型。初版隔离测试含 Pydantic 837 passed、不含 832 passed/5 skipped；最终实现方报告 Core/workspace 各 845 passed、442 定向、19 Timing 专项、ruff/format/diff 通过。最终 [Core CI](https://github.com/lilislight/autoagent-next/actions/runs/49277907860) Linux/macOS Intel/Windows 各 845 passed，Windows 五轮各 25 passed；Review 核对原始日志及源码树一致。此前基准普通路径变化较小，带 Timeout Stream 与短 Backoff Retry 有可接受的额外开销；最终清理补丁未重跑基准。macOS ARM 及 SDK 集成仍待验证。详见 [需求](requirements/CORE-TIMING-CORRECTNESS.md)、DEC-039、[实现报告](reports/REPORT-CORE-TIMING-CORRECTNESS.md)、[最终验收](reviews/CORE-TIMING-CORRECTNESS-ACCEPTANCE.md)。负责人授权合入 main 后同步 agent-rebuild、host；本次不改变其他包独立开发契约。

### SubWorkflow Group Metadata（定向维护）

**状态：已验收（2026-12-16 负责人确认）。** 基线 main `d5b35d86c601ddb852017e62f51632ccd03fb9ef`，开发分支 core-dev，Group 实现 `5ab5e526f7ce3aa94a4fabc80033b233934e86c0`，最终测试修复与验收源码 `236e43539316335db66f0d0e96a9ce4f23f512fa`，生产源码树 `f2686f505c4c0d10b48267f7f568a564131fc7b3`。WorkflowIR.groups 提供真实静态 placement 层级及最终直接 Node 归属；公开 frozen/slots WorkflowGroupIR，保留既有构造、展开、运行与恢复语义。实现方报告 Core/Workspace 各 851 passed，隔离无 Pydantic 846 passed/5 skipped、wheel/sdist 成功，lint、Python format、diff 通过（9 份既有 Markdown format 差异未修改）。最终 [三平台 CI](https://github.com/lilislight/autoagent-next/actions/runs/49810993783) Linux/macOS Intel/Windows 各 851 passed，Windows 既有 Timing 五轮各 25 passed；本次修复的 Stream 测试由全量覆盖。Windows 原失败的受控复现支持提前唤醒导致测试前提失效，未改变 Runtime。编译微基准成本已接受，不开展无关优化。见 DESIGN §4.3.1、DEC-040、[需求](requirements/SUBWORKFLOW-GROUP-METADATA.md)、[实现报告](reports/REPORT-SUBWORKFLOW-GROUP-METADATA.md)、[最终验收](reviews/SUBWORKFLOW-GROUP-METADATA-ACCEPTANCE.md)。负责人授权合 main 后同步 Host、Agent；Host 可消费已验收 groups，不改变其既定实现顺序。

### Invocation Result Context（定向维护）

**状态：已验收（2026-12-17 负责人确认）。** 基线 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283`，开发分支 core-dev，最终实现 `b53e5c02a8ba6aca75f42b067f427f4da1251a21`，生产源码树 `773db43b1061b767d4c5b88676fc46ab7a676b1d`。默认公开 Context，复用唯一 Live Context、非终态稳定边界浅快照、终态保留真实已提交产物，Context Patch 纳入 Watch；不改变原有 Patch、业务值所有权、Event/Checkpoint 格式、控制和恢复协议。生产代码净增 0 行，无新增依赖。实现方报告 277 定向、Core/Workspace 各 864 passed、隔离 859 passed/5 skipped、sdist/wheel、lint/Python format/diff 通过（9 份既有只读 Markdown 格式差异保留）。[最终三平台 CI](https://github.com/lilislight/autoagent-next/actions/runs/49839537362) Linux/macOS Intel/Windows 各 864 passed；Windows 原有 Timing 五轮各 25 passed。接受终态 Context 引用寿命及稳定边界顶层复制成本；不增加可选配置或 Session/Host 逻辑。见 DEC-041、DESIGN §11–12、[维护需求](requirements/INVOCATION-RESULT-CONTEXT.md)、[实现报告](reports/REPORT-INVOCATION-RESULT-CONTEXT.md)、[最终验收](reviews/INVOCATION-RESULT-CONTEXT-ACCEPTANCE.md)。负责人授权合 main 后同步 Agent、Host；Host 后续设计 Result 时纳入可消费的原生 Context。

### Invocation Runtime Bindings（定向维护）

**状态：已验收（2026-12-23 负责人确认）。** 初始需求基线 `core-dev@8e18f6c99b3b3fa19765c5dc14dedcc3274bb325`，审查对齐基线 `074bdb2`，实现及测试提交 `0cdc526`。新增可选 `Invocation(..., bindings=...)`、`load`/`from_checkpoint` 重绑定与只读 `RuntimeAPI.current().bindings`，同步修正独立嵌套 `Invocation` 的外层 `RuntimeAPI` 隔离边界；延续 `DEC-036` R13 流式 Chunk Mapper 可见性，明确 Core 自动隔离与开发者主动传递边界，Segment/Slot 退出、`unload()` 与终态及时解除绑定引用；生产仅改动 4 个文件，无新增依赖，Checkpoint 版本保持 1。实现方报告定向 269（含 23 项新增与 6 类 `weakref` 回归）、Core/Workspace 各 887 passed、隔离 882 passed/5 skipped、sdist/wheel、lint/format/diff 通过；[三平台 CI #51406417784](https://github.com/lilislight/autoagent-next/actions/runs/51406417784)（Ubuntu/macOS Intel/Windows）各 887 passed，Windows 既有 Timing 五轮各 25 passed；小规模性能抽查未配置路径 −2.0% 至 +2.8%，无明显退化。见 DEC-042、DESIGN §7/§9/§12.4、[维护需求](requirements/RUNTIME-BINDINGS.md)、[实现报告](reports/REPORT-RUNTIME-BINDINGS.md)、[最终验收](reviews/RUNTIME-BINDINGS-ACCEPTANCE.md)。负责人授权合入 `main` 后同步 `agent-rebuild`（解锁 Phase 8）与 `host`。

### 重入控制与 SubWorkflow 端点作用域修复（定向维护）

**状态：已验收（2026-12-27 负责人确认）。** 审查基线 `core-dev@c34ed09d833b644d787a3f78c965b806b7a9c869`，首轮修复 `f48bff8`，自挂载前缀碰撞补充修复及最终验收提交 `5fde2e5`（生产源码树 `7da7c6791630ba669b1fb46f5004f72a321143d1`）。修复三项正确性边界：① `_admit_segments()` 内外层循环复核 `running` 状态，收敛 `eager_task_factory` 下重入 `pause()`/`cancel()` 后的批次准入；② `OperatorCallStarted` 同步回调触发取消后在 `execute_segment()` 内立即短路跳过业务 Handler/Reducer 执行（`off`/`basic` 零闭包分配，保持 `pausing` 契约）；③ `expansion._endpoint()` 显式返回 `(resolved, valid)` 并配合 `_AuthoredEdge` 非法端点标志与可达裁剪，杜绝跨父/祖先/兄弟及自挂载前缀意外连接（正式收紧历史 `PHASE5-REVIEW.md` §4 R1 端点回退注记，统一报 `EDGE_ENDPOINT_UNKNOWN`）。仅改动 `runtime/runtime.py`、`executor/unit.py`、`compiler/expansion.py` 三文件，零新增依赖。实现方报告新增 25 项回归、Core/Workspace 各 924 passed、隔离无 Pydantic 919 passed/5 skipped、含 Pydantic 924 passed、lint/format/diff/build 通过；[三平台 CI #52070666572](https://github.com/lilislight/autoagent-next/actions/runs/52070666572)（Ubuntu/macOS Intel/Windows）各 924 passed，Windows 五轮计时回归各 25 passed。见 DESIGN §4.3、[实现报告](reports/REPORT-REENTRANT-CONTROL-AND-SUBWORKFLOW-ENDPOINTS.md)、[最终验收](reviews/REENTRANT-CONTROL-AND-SUBWORKFLOW-ENDPOINTS-ACCEPTANCE.md)。负责人授权合入 `main` 后单向同步 `agent-rebuild` 与 `host`。

### User Event 逐事件持久化开关（定向维护）

**2026-12-30 已验收。** 实现 `cf0d79b`，见[验收记录](reviews/USER-EVENT-PERSISTENCE-ACCEPTANCE.md)。 DEC-043 在 UserEventSpec 和 UserEvent 上增加默认 True 的 persist 字段，保留实时交付与编号。Core 范围见[专项需求](requirements/USER-EVENT-PERSISTENCE.md)，历史写入过滤由 Host 后续接入。
