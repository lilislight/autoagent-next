# AutoAgent Host — 开发路线图

## 1. 当前状态

Host 独立开发分支 `host`，初始基线 main `227171c41b5fe71ef22320b78a3e7cc876987bb6`。工程骨架已提交（`767de6a`），Workspace lockfile 已更新（`29c1749`）；**Phase 1（进程内 Workflow Registry，原 Phase 1.1）**已于 2026-12-18 经负责人确认正式验收（[Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)）；**Phase 2 已于 2026-12-29 经负责人确认正式验收**，见[验收记录](reviews/PHASE2-ACCEPTANCE.md)。

已同步的 Core 基线：

- Core DEC-038（原生 Checkpoint 与独立同步 Event Handler）：经 main `eca12dd941381ff78f6e52a8b0f382b7534ce904` / [PR #7](https://github.com/lilislight/autoagent-next/pull/7) 合入 host（`9e3369599d3e9180048e8e0b31f2ce52553cef8f`），见 HD-004；
- Core DEC-040（SubWorkflow Group Metadata）：经 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283` 同步；
- Core DEC-041（Invocation Result Context）：经 main `f66151725903045a57da89a6b7263d09970babcb` 同步；
- Core DEC-042（Invocation Runtime Bindings）：Core 正式验收提交 `0cdc526` 已同步至 host，见 [DESIGN §4](DESIGN.md#4-最新-core-公共接口约束2026-12-27-同步基线)。
- Core DEC-043（UserEvent 逐条 `persist`，默认 True）：正式验收提交 `7c102f6`，经 main `ad0ffcf` 同步至 host `d83c5b1`。

2026-12-27 负责人确认调整为纵向 6 阶段路线图（HD-010，替代 HD-005）；2026-12-28 负责人确认全异步公开边界与 Phase 2 运行时托管范围（HD-011），将实时事件订阅统一并入 Phase 5。2026-12-29 补充驱动与观察生命周期约定（HD-012）。2026-12-29 确认 HD-013。Phase 2 验收基线为 `30c2e5a`。2026-12-30 已确认 HD-014 的数据隔离、记录粒度与保存配置。HD-015 已确认 Phase 3 独立数据层范围。HD-016 补充编码、存储边界与 Phase 4 分期。Phase 3 已于 2026-12-30 正式验收，2026-12-31 [Phase 4.1.1 与 4.1.2 正式验收](reviews/PHASE4.1.1-4.1.2-ACCEPTANCE.md)，源码基线 `e94c0f3`。

## 2. 阶段总览

| Phase | 名称 | 核心范围 | 状态 |
| --- | --- | --- | --- |
| 0 | Initialization | 工程骨架、Workspace lockfile、Core 同步 | 已完成（未独立构建验收） |
| 1 | Workflow Registry（进程内） | `WorkflowRegistry`、编译共享 `WorkflowIR`、单份静态 Metadata 与 Entry Schema | **已正式验收**（2026-12-18，原 Phase 1.1） |
| 2 | 进程内 Host 运行时闭环 | `Host` 启停与优雅关闭、工作流注册集成、Invocation 驻留与前后台驱动、控制透传、`bindings` 注入、摘要/结果/Watch 观察 | **已正式验收（2026-12-29）** |
| 3 | 统一数据模型、Codec 与 MemoryStorage | 3.1 数据契约与编码、3.2 独立存储、3.3 真实数据与契约验证 | **已正式验收** |
| 4 | Host 存储集成与 DatabaseStorage | 4.1 内存生命周期集成、4.2 数据库后端、4.3 跨进程恢复与一致性验证 | 4.1.1、4.1.2 已验收，4.1.3 设计已确认，待实施 |
| 5 | Event 管线与一致性观测 | Core 双通道同步 Handler 接入、进程内实时订阅、同步边界编码隔离、异步 Buffer 与批量 Writer、Backpressure、flush、历史+实时衔接及性能验证 | 待设计与实现 |
| 6 | 跨包集成与最终验收 | 结合真实 `autoagent-agent` 模拟 CLI / Local Server / Evaluation 消费场景、并发/故障回归、Benchmark 与发版验收 | 待实施 |

## 3. Phase 0 — Initialization

建立独立 Package、分支、Workspace 配置和基础设计文档；遵守独立开发、经 main 同步已验收能力的原则。不引入未确认功能或数据库依赖。

## 4. Phase 1 — Workflow Registry（进程内，已验收）

沿用原 Phase 1.1 的功能设计与先行实现验收结果，契约见 [DESIGN §7](DESIGN.md#7-workflow-registry) 与 HD-006/007/008/009。

- 交付范围：进程内 `WorkflowRegistry`、`(workflow_id, version)` 身份与版本共存、重复注册报错、编译共享 `WorkflowIR`、单份 JSON 兼容静态 Metadata（含 Core DEC-040 Group）及 Summary / Graph / Definition / Entry Schema 查询。
- 历史证据：需求见 [PHASE1.1](requirements/PHASE1.1.md)，首次实现（`058944c`）及审查见 [PHASE1.1-REVIEW](reviews/PHASE1.1-REVIEW.md)，重写实现（`8403f40`）、修复（`7ae4e13`）及独立复验（`65cb6c3`）见 [PHASE1.1-REWRITE-REVIEW](reviews/PHASE1.1-REWRITE-REVIEW.md)，正式验收记录见 [PHASE1.1-ACCEPTANCE](reviews/PHASE1.1-ACCEPTANCE.md)（2026-12-18 通过）。
- Phase 3 提供历史 Metadata 独立存取，Phase 4 规划跨重启结构冲突检查。Registry 自动写入在 Phase 4.1 接入。

## 5. Phase 2 — 进程内 Host 运行时闭环

[正式验收记录](reviews/PHASE2-ACCEPTANCE.md) · 2026-12-29 · `30c2e5a`

目标：在纯进程内跑通基于 Core 的多 Workflow、多 Invocation 并发托管闭环，为后续存储、持久化与事件管线提供稳定且零破坏演进的运行时底座。需求见 [PHASE2](requirements/PHASE2.md)，契约见 [DESIGN §8](DESIGN.md#8-host-运行时托管phase-2-已确认契约) 与 HD-011、HD-012、HD-013。

- **全异步边界**：确认 `Storage` 统一全 `async`，`Host` 写/控制/注册/查询全 `async`，仅构造、只读属性与 `watch` 保持同步入口，确保 Phase 3–5 增量扩展零破坏。
- **生命周期**：启动、单 Loop 归属、初始注册、待调度任务清理与运行中驱动优雅关闭。
- **Workflow 注册集成**：复用 Phase 1 `WorkflowRegistry`，支持初始化与运行期异步注册、静态定义/图/入口查询。
- **执行**：后台 submit 与 wait、前台 Core 控制透传、版本解析和 bindings。移除旧后台受理检测及重复控制逻辑。
- **观察与结果**：轻量任务摘要与多任务筛选列表（不含大上下文/产出）、单任务原生 `InvocationResult`（含 DEC-041 `context`）与由 Host 管理生命周期的 `watch`。
- **明确不包含**：本阶段不接入 Core Runtime/User Event 回调与实时事件订阅（统一归入 Phase 5），不做 Codec、Storage 与 Checkpoint/Unload/Load。
- **阶段验收标志**：能用 `Host` 在内存中并发托管多个真实 Workflow（含暂停、挂起审批恢复、后台运行与等待取消保护、`bindings` 注入、多版本隔离与 Host 优雅关闭收尾）。
- 后续维护见 [Watch 跨 Loop 审查](reviews/PHASE2-WATCH-LOOP.md)。不改变既有验收结论，不并入 Phase 3。

## 6. Phase 3 — 统一数据模型、Codec 与 MemoryStorage

[正式需求与验收标准](requirements/PHASE3.md) · HD-015 · 三个子阶段已提交[首轮实现报告](reports/REPORT-PHASE3.md)。基线 `c851594` 的[审查与修复要求](reviews/PHASE3-REVIEW.md)列出 2 项 P1 和 3 项 P2。[首轮修复](reports/REPORT-PHASE3-FIX.md)后，[二次审查](reviews/PHASE3-REVIEW-R2.md)确认 4 项通过，P1-02 经[专项修复](reports/REPORT-PHASE3-FIX-R2.md)和 PrivateAttr 修复后关闭。见 [Phase 3 正式验收](reviews/PHASE3-ACCEPTANCE.md)。

| 子阶段 | 交付 | 验收重点 |
| --- | --- | --- |
| 3.1 | 五类 Record、StorageOptions、统一 Codec | 默认值、双向编解码、JSON 展示、严格快照与局部降级 |
| 3.2 | 14 个异步 Storage 方法及 MemoryStorage | 部分更新、隔离、单次写入原子性、Cursor 与 Sequence 分页 |
| 3.3 | 可复用契约与真实数据验证 | Core 快照往返后继续执行、共享引用、真实 Agent 模型、Phase 2 回归 |

验收以数据层可独立使用为准。Phase 4.1 接入 Registry 与 Host 自动持久化、卸载与加载、并发控制和存储失败通知，再验证数据库重启恢复。终态先保留驻留，不预设自动释放。删除、跨方法事务、历史 Fork/Rerun 及大对象策略不在本阶段。

## 7. Phase 4 — Host 存储集成与 DatabaseStorage

HD-016 确认交付次序。HD-018 至 HD-020 确认 [Phase 4.1.1 需求](requirements/PHASE4.1.1.md)。HD-021、HD-022 确认 [Phase 4.1.2 需求](requirements/PHASE4.1.2.md)。HD-023 至 HD-025 确认 [Phase 4.1.3](requirements/PHASE4.1.3.md) 需求。4.1.4 起为规划，具体契约另行确认。

| 子阶段 | 范围 | 验收重点 |
| --- | --- | --- |
| 4.1.1 Host 入口与 Workflow | 收回公开 Registry，可选 Storage 与独立 Codec，注册写入及统一查询 | 默认无存储，显式 MemoryStorage。验证冲突、失败隔离、合并分页及版本解析。[已验收](reviews/PHASE4.1.1-4.1.2-ACCEPTANCE.md) |
| 4.1.2 Invocation | 创建与稳定边界写入、当前与历史摘要和详情 | 验证驻留优先、保存选项、原生结果与展示数据的边界。[已验收](reviews/PHASE4.1.1-4.1.2-ACCEPTANCE.md) |
| 4.1.3 Checkpoint 与驻留管理 | 原生快照、严格保存、手动卸载与加载、进度校验 | 验证过期拒绝、失败保护与重新绑定后继续执行。待实施 |
| 4.1.4 集成验证 | 存储失败通知与并发协调 | 验证失败可见性、业务结果隔离及并发一致性 |
| 4.2 DatabaseStorage | SQLAlchemy ORM、SQLite 与 PostgreSQL，五类记录、索引、连接生命周期、单次事务和批量写入 | 复用 Phase 3 契约测试，验证独立写入、冲突与分页一致性，不维护完整内存历史副本 |
| 4.3 恢复与验证 | 跨进程重新注册与结构冲突检查、数据库一致性及性能验证 | 重启后查询已保存的五类历史，从数据库快照注入新 bindings 并继续执行，核对业务结果与 Context |

Phase 4 可以通过 Storage API 直接写入事件验证后端。Core 双通道采集与后台 Writer 仍在 Phase 5 接入。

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
