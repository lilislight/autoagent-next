# AutoAgent Host — 开发路线图

## 1. 当前状态

Host 独立开发分支 `host`，初始基线 main `227171c41b5fe71ef22320b78a3e7cc876987bb6`。工程骨架已提交（`767de6a`），Workspace lockfile 已更新（`29c1749`）；**Phase 1（进程内 Workflow Registry，原 Phase 1.1）**已于 2026-12-18 经负责人确认正式验收（[Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)）；**Phase 2 已于 2026-12-29 经负责人确认正式验收**，见[验收记录](reviews/PHASE2-ACCEPTANCE.md)。

已同步的 Core 基线：

- Core DEC-038（原生 Checkpoint 与独立同步 Event Handler）：经 main `eca12dd941381ff78f6e52a8b0f382b7534ce904` / [PR #7](https://github.com/lilislight/autoagent-next/pull/7) 合入 host（`9e3369599d3e9180048e8e0b31f2ce52553cef8f`），见 HD-004；
- Core DEC-040（SubWorkflow Group Metadata）：经 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283` 同步；
- Core DEC-041（Invocation Result Context）：经 main `f66151725903045a57da89a6b7263d09970babcb` 同步；
- Core DEC-042（Invocation Runtime Bindings）：Core 正式验收提交 `0cdc526` 已同步至 host，见 [DESIGN §4](DESIGN.md#4-最新-core-公共接口约束2026-12-27-同步基线)。

2026-12-27 负责人确认调整为纵向 6 阶段路线图（HD-010，替代 HD-005）；2026-12-28 负责人确认全异步公开边界与 Phase 2 运行时托管范围（HD-011），将实时事件订阅统一并入 Phase 5。2026-12-29 补充驱动与观察生命周期约定（HD-012）。2026-12-29 确认 HD-013。Phase 2 验收基线为 `30c2e5a`。2026-12-30 已确认 HD-014 的数据隔离、记录粒度与保存配置。下一步讨论保存时机、失败处理与恢复契约。

## 2. 阶段总览

| Phase | 名称 | 核心范围 | 状态 |
| --- | --- | --- | --- |
| 0 | Initialization | 工程骨架、Workspace lockfile、Core 同步 | 已完成（未独立构建验收） |
| 1 | Workflow Registry（进程内） | `WorkflowRegistry`、编译共享 `WorkflowIR`、单份静态 Metadata 与 Entry Schema | **已正式验收**（2026-12-18，原 Phase 1.1） |
| 2 | 进程内 Host 运行时闭环 | `Host` 启停与优雅关闭、工作流注册集成、Invocation 驻留与前后台驱动、控制透传、`bindings` 注入、摘要/结果/Watch 观察 | **已正式验收（2026-12-29）** |
| 3 | 统一数据模型、Codec 与 MemoryStorage | 5 类标准记录契约、默认通用 `Codec`、`Storage` 契约、`MemoryStorage`、Checkpoint/Unload/Load、终态释放与 Registry 历史留存 | **设计讨论中，未实施** |
| 4 | DatabaseStorage（SQLAlchemy） | SQLite / PostgreSQL ORM 表结构、索引、事务、分页查询与批量写入，打通跨进程重启恢复 | 待设计与实现 |
| 5 | Event 管线与一致性观测 | Core 双通道同步 Handler 接入、进程内实时订阅、同步边界编码隔离、异步 Buffer 与批量 Writer、Backpressure、flush、历史+实时衔接及性能验证 | 待设计与实现 |
| 6 | 跨包集成与最终验收 | 结合真实 `autoagent-agent` 模拟 CLI / Local Server / Evaluation 消费场景、并发/故障回归、Benchmark 与发版验收 | 待实施 |

## 3. Phase 0 — Initialization

建立独立 Package、分支、Workspace 配置和基础设计文档；遵守独立开发、经 main 同步已验收能力的原则。不引入未确认功能或数据库依赖。

## 4. Phase 1 — Workflow Registry（进程内，已验收）

沿用原 Phase 1.1 的功能设计与先行实现验收结果，契约见 [DESIGN §7](DESIGN.md#7-workflow-registry) 与 HD-006/007/008/009。

- 交付范围：进程内 `WorkflowRegistry`、`(workflow_id, version)` 身份与版本共存、重复注册报错、编译共享 `WorkflowIR`、单份 JSON 兼容静态 Metadata（含 Core DEC-040 Group）及 Summary / Graph / Definition / Entry Schema 查询。
- 历史证据：需求见 [PHASE1.1](requirements/PHASE1.1.md)，首次实现（`058944c`）及审查见 [PHASE1.1-REVIEW](reviews/PHASE1.1-REVIEW.md)，重写实现（`8403f40`）、修复（`7ae4e13`）及独立复验（`65cb6c3`）见 [PHASE1.1-REWRITE-REVIEW](reviews/PHASE1.1-REWRITE-REVIEW.md)，正式验收记录见 [PHASE1.1-ACCEPTANCE](reviews/PHASE1.1-ACCEPTANCE.md)（2026-12-18 通过）。
- 后续补齐：历史 Metadata 持久化与跨重启结构冲突检查分别在 Phase 3（MemoryStorage）与 Phase 4（DatabaseStorage）接入，不新增注销或隐式替换接口。

## 5. Phase 2 — 进程内 Host 运行时闭环

[正式验收记录](reviews/PHASE2-ACCEPTANCE.md) · 2026-12-29 · `30c2e5a`

目标：在纯进程内跑通基于 Core 的多 Workflow、多 Invocation 并发托管闭环，为后续存储、持久化与事件管线提供稳定且零破坏演进的运行时底座。需求见 [PHASE2](requirements/PHASE2.md)，契约见 [DESIGN §8](DESIGN.md#8-host-运行时托管phase-2-已确认契约) 与 HD-011、HD-012、HD-013。

- **全异步边界**：确认 `Storage` 统一全 `async`，`Host` 写/控制/注册/查询全 `async`，仅构造、只读属性与 `watch` 保持同步入口，确保 Phase 3–5 增量扩展零破坏。
- **生命周期**：启动、单 Loop 归属、初始注册、待调度任务清理与运行中驱动优雅关闭。
- **Workflow 注册集成**：复用 Phase 1 `WorkflowRegistry`，支持初始化与运行期异步注册、静态定义/图/入口查询。
- **执行**：后台 submit 与 wait、前台 Core 控制透传、版本解析和 bindings。移除旧后台受理检测及重复控制逻辑。
- **观察与结果**：轻量任务摘要与多任务筛选列表（不含大上下文/产出）、单任务原生 `InvocationResult`（含 DEC-041 `context`）与由 Host 管理生命周期的 `watch`。
- **明确不包含**：本阶段不接入 Core Runtime/User Event 回调与实时事件订阅（统一归入 Phase 5），不做 Codec、Storage 与 Checkpoint/Unload/Load（归入 Phase 3/4）。
- **阶段验收标志**：能用 `Host` 在内存中并发托管多个真实 Workflow（含暂停、挂起审批恢复、后台运行与等待取消保护、`bindings` 注入、多版本隔离与 Host 优雅关闭收尾）。

## 6. Phase 3 — 统一数据模型、Codec 与 MemoryStorage

[阶段需求与待决问题](requirements/PHASE3.md) · HD-014 部分设计已确认，尚未进入实施。

目标：基于 Phase 2 跑实的执行语义，一次性定准统一数据模型、默认通用 `Codec` 与 `Storage` 契约，并在内存模式下打通 Checkpoint 恢复与历史查询全闭环。

- **统一数据模型与所有权**：汇总并定稿 5 类标准记录——Workflow Metadata、Invocation 记录与 Result/Context、Checkpoint、RuntimeEvent、UserEvent；明确复用 Core 公开类型与 Host 记录的边界、缺失 vs `None`、复合 Key、以及 `Result.context` 的可选/策略化保存（不强制全量持久化）；结合真实 Agent 负载（大消息列表、Tool Result、二进制载荷）评估普通编码、压缩或内容去重的必要性，不预设 Artifact Store。
- **默认通用 Codec**：实现覆盖公开 Core 类型及常见 Pydantic/原生业务对象的默认 Codec（API、格式、扩展注册与失败语义），保留原生执行路径不强制编码的契约。
- **Storage Contract 与 MemoryStorage**：定义可独立使用的 `Storage` 读写、查询、分页、过滤、删除、批量与事务契约；实现默认 `MemoryStorage`（历史默认保留、支持显式清理）作为后续数据库实现的对照基线。
- **Checkpoint、Unload/Load、终态释放与 Registry 历史留存**：打通稳定边界原生 Checkpoint 提取→编码落储→`unload()` 释放内存→`load()` 重绑定新 `bindings` 恢复执行的完整闭环；处理旧 Checkpoint 与既有事件历史的关联、Workflow ID/Version 校验与终态对象释放；补齐 Registry 历史 Metadata 写入与查询。
- **阶段验收标志**：内存模式下完成“执行 → 历史查询 → 编码 Checkpoint 卸载 → 重新加载并注入新 `bindings` 继续执行”的完整闭环。

## 7. Phase 4 — DatabaseStorage（SQLAlchemy）

目标：落地面向生产可用的关系型数据库存储，使 Host 具备真正的跨进程持久化与恢复能力。

- **SQLAlchemy ORM 实现**：支持 SQLite（开发/本地嵌入式）与 PostgreSQL（服务化/多 Worker 单实例存储），落地 5 类标准记录的表结构、索引、连接生命周期、事务边界与批量写入接口。
- **契约一致性**：通过与 Phase 3 `MemoryStorage` 共用的完整 `Storage` 契约测试套件；补齐跨重启重新注册 Workflow 的结构冲突检查；明确上层业务产品扩展自有数据库表与共享事务的方式。
- **内存约束**：数据库模式不维护完整内存历史副本；本阶段提供同步/批量写入接口，暂不实现后台异步缓冲 Writer（留至 Phase 5）。
- **阶段验收标志**：进程重启后可从 SQLite / PostgreSQL 查询全部历史 Metadata、Invocation、Result 与 Event，并基于数据库中的 Checkpoint 注入新 `bindings` 恢复挂起中的 Workflow。

## 8. Phase 5 — Event 管线与一致性观测

目标：统一接入 Core 的 RuntimeEvent / UserEvent 双通道回调，补齐进程内实时事件订阅与数据库模式下的高频异步落盘管线，保障高吞吐流式场景下的执行延迟、内存可控性与观测一致性。

- **双通道 Handler 接入与进程内实时事件订阅**：对接 Core 独立同步 `runtime_event_handler` / `user_event_handler` 与 `runtime_event_level`，妥善处理构造期 `InvocationCreated` 登记时序与 Handler 异常隔离；提供低延迟进程内实时事件订阅与慢消费者隔离机制。
- **同步边界编码隔离与异步 Writer**：在 Core 同步 Event Handler 返回前完成必要的快照编码/隔离，交由异步 Buffer 与批量 Writer 落盘；提交成功后及时释放临时内存引用，不依赖 Invocation 进入终态。
- **Backpressure、错误可见性与 Flush**：落地 Buffer 上限、背压策略、写入失败重试与持久化失败对外可见性，以及 Host 关闭 / 显式查询前的可靠 flush 协调。
- **实时订阅与历史查询一致性**：实现“历史/增量查询 + 实时订阅”的无遗漏、无乱序衔接，覆盖断线重连与订阅取消，支撑上层 Server / CLI / Agent App（不引入分布式消息总线）。
- **Event 性能验证**：针对高频 Stream、Map 与多并发 Invocation 进行可复现基准测试，验证吞吐、主循环延迟、积压背压、内存释放与关闭可靠性。

## 9. Phase 6 — 跨包集成与最终验收

目标：完成 Host 全模块集成与发版前最终验收，不提前实现上层产品。

- **综合场景验证**：结合真实 `autoagent-agent` 模拟 CLI、Local Server 与 Evaluation 的控制、流式订阅、历史查询与挂起恢复消费场景（不实现产品功能）。
- **全维度回归**：覆盖 Memory 长跑与显式清理、SQLite/PostgreSQL 并发读写与事务、高频 Event 积压与释放、Residency 内存释放（`weakref` 验证）、跨进程 Checkpoint 恢复，以及编码/写入异常与关闭可靠性。
- **工程与发版门禁**：按根 `AGENTS.md` 完成隔离测试、Package 与 Workspace 全量测试、Lint、Format、Wheel/Sdist Build、三平台 CI 与可复现 Benchmark；记录实际结果、基线与限制，经负责人最终确认后合并回 `main`。

## 10. 范围约束与文档维护

- Host 仅提供单 Worker 内创建、查询、控制、等待和持久化多个 Invocation 的通用能力；不内置父子 Invocation 关系、Spawn/Await 编排协议或跨 Worker 路由。
- Session、Conversation、LLM/Tool/Skills、用户权限、Cron、Worker 与分布式调度、Server、CLI、UI、Evaluation 均不属于本路线图；不预设 Artifact Store、自动故障恢复、运行中 Checkpoint 或 Event Replay 恢复。
- 每个阶段在实施前先将确认的设计结论同步至 [DESIGN](DESIGN.md) 与必要的 [DECISIONS](DECISIONS.md)，再形成增量 `requirements` 文档，明确范围与验收标准；未决提案明确标记。
- Coding Agent 仅更新 `docs/reports/`；Plan/Review Agent 维护设计、决策、路线图与需求；正式验收与合入 `main` 均须经负责人确认。保留全部历史需求、审查和报告，不用新设计重写历史证据。
