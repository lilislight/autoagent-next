# AutoAgent Host — 开发路线图

## 1. 当前状态

Host 独立开发分支 `host`，初始基线 main `227171c41b5fe71ef22320b78a3e7cc876987bb6`。工程骨架已提交（`767de6a`），Workspace lockfile 已更新（`29c1749`）；Phase 1.1 独立实现于 2026-12-18 经负责人确认正式验收（[Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)）；下一步为 Phase 1.2 功能详细设计，其余 Host 功能尚未实施。

Core DEC-038 已验收；main `eca12dd941381ff78f6e52a8b0f382b7534ce904` 已经 [PR #7](https://github.com/lilislight/autoagent-next/pull/7) 合入 host（`9e3369599d3e9180048e8e0b31f2ce52553cef8f`）。已核对公共接口与分支包含关系。当前基线为原生 Checkpoint、独立同步 Event Handler，见 [DESIGN](DESIGN.md) §4 与 [DECISIONS](DECISIONS.md) HD-004。

2026-12-13 负责人确认调整路线图（HD-005）：先自顶向下确定功能与数据语义，再自底向上设计和实现数据基础设施、Events 与 Host。原 Storage-first 详细设计顺序被替代，已确认功能边界不变。Phase 1.1 Workflow Registry 功能设计已收口（HD-006、HD-007），独立部分获准先行开发（HD-008）；下一设计步骤 Phase 1.2。Core Group Metadata 已验收并经 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283` 同步；Phase 4.1 的该项依赖已满足。Core DEC-041 Invocation Result Context 已验收并经 main `f66151725903045a57da89a6b7263d09970babcb` 同步；Phase 1.2 将 Context 纳入原生 Result 消费与数据生命周期设计。阶段划分不构成未确认功能的实现授权。

## 2. 阶段总览

| Phase | 内容 | 状态 |
| --- | --- | --- |
| 0 | Initialization | 工程骨架、lockfile、Core 同步已完成；未独立构建验收 |
| 1.1 | Workflow Registry | 独立实现已正式验收（2026-12-18），见 [验收记录](reviews/PHASE1.1-ACCEPTANCE.md) |
| 1.2 | Invocation、Task、Result 与执行控制 | 下一步：详细设计 |
| 1.3 | Runtime Event / User Event 管理 | 待设计 |
| 1.4 | Checkpoint、Recovery 与 Residency | 待设计 |
| 1.5 | Host Lifecycle | 待设计 |
| 1.6 | 统一数据模型与数据生命周期 | 待设计 |
| 2.1 | Codec | 待设计与实现 |
| 2.2 | Storage Contract 与数据所有权 | 待设计与实现 |
| 2.3 | MemoryStorage | 待设计与实现 |
| 2.4 | DatabaseStorage | 待设计与实现 |
| 3.1 | Event Handler 与分发 | 待实现 |
| 3.2 | Buffer 与 Writer | 待实现 |
| 3.3 | 实时订阅与历史查询一致性 | 待实现 |
| 3.4 | Event 性能验证 | 待实施 |
| 4.1 | Workflow Registry | 待实现 |
| 4.2 | Invocation、Task、Result 与执行控制 | 待实现 |
| 4.3 | Checkpoint、Recovery 与 Residency | 待实现 |
| 4.4 | Lifecycle 与统一 Query API | 待实现 |
| 5 | Integration & Performance | 待实施 |

## 3. Phase 0 — Initialization

建立独立 Package、分支、Workspace 配置和基础设计文档；遵守独立开发、经 main 同步已验收能力的原则。不引入未确认功能或数据库依赖。

## 4. Phase 1 — Host Functional Design

目标：进行功能详细设计，默认不编写生产代码；负责人明确授权的 Phase 1.1 独立实现是局部例外。每个功能域确定对外能力、对象及关联关系、数据产生/更新/释放时机、持久化需求、消费与查询需求、所有权及异常语义。不提前确定 ORM 表、数据库字段类型或具体编码算法。逐项确认并保存结论，允许跨功能域回看和校正，不将讨论中的提案当成已批准契约。

### 1.1 Workflow Registry

功能设计已收口，见 [DESIGN §7](DESIGN.md#7-workflow-registry) 与 HD-006/HD-007。注册、身份、编译共享、历史 Metadata、Graph/Inspector 查询与 Entry Schema 的功能契约已记录。Core Group Metadata 已验收并同步，Phase 4.1 的该项实现依赖已满足；具体存储、外部输入转换与格式演进由后续阶段确定。先行实现的范围及验收见 [PHASE1.1](requirements/PHASE1.1.md)：仅进程内 Registry、Metadata 与 Entry Schema，不含 Storage；首次实现已提交（`058944c`），审查见 [PHASE1.1-REVIEW](reviews/PHASE1.1-REVIEW.md)；负责人要求直接重写，更新后的 requirements 为唯一实施依据（HD-009）。旧实现及报告保留历史证据。重写实现 `8403f40`、修复 `7ae4e13` 经独立复验（`65cb6c3`，[重写审查](reviews/PHASE1.1-REWRITE-REVIEW.md)）后，于 2026-12-18 获负责人正式验收（[Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)）。进程内 Registry 已可供后续阶段使用；完整 Storage 与生命周期集成继续留在 Phase 4.1。

### 1.2 Invocation、Task、Result 与执行控制

- 确定 Invocation 身份、记录与 Core 对象、执行 Task、结果之间的关系；区分运行 Task 结束与 Invocation 终态。
- 确定创建、运行、后台执行、等待、Run/Pause/Cancel/Respond/Resume 控制语义及 event loop ownership。
- 确定实时状态、历史记录、结果与错误的保存和查询需求；将 Core DEC-041 的 InvocationResult.context 纳入可消费原生产物，明确 live/稳定边界/终态语义、引用生命周期及保存和查询策略，不默认要求全部 Context 持久化；不复制 Core 状态机。

### 1.3 Runtime Event / User Event 管理

- 确定两种独立同步 Handler 与 runtime_event_level 的采集、分发、保存、消费及查询需求；不改变 Core Event 契约。
- 考虑构造期间 Event、无 Handler 不采集、独立序号、序号空洞、Handler 异常隔离及持久化失败可见性。
- 明确高频 Stream/Map、多 Invocation、实时订阅与历史查询的一致性目标；讨论缓冲、批量写入、Backpressure、flush、失败处理和生命周期的功能契约，不提前锁定具体算法。

### 1.4 Checkpoint、Recovery 与 Residency

- 确定稳定边界 Checkpoint 的保存时机、数量/保留、加载、卸载及恢复语义；Checkpoint 不经 Event Handler，终态结果独立。
- 明确旧 Checkpoint 与已有事件历史的关系、Workflow ID/Version 依赖、恢复/保存/卸载失败和内存释放。
- 区分 Invocation 驻留、待写数据驻存与历史保留；不建立第二套 RuntimeState，不新增 Core 未提供的 Fork、运行中 Checkpoint 或 Event Replay。暂不内置自动卸载、LRU 或定时清理。

### 1.5 Host Lifecycle

- 确定 Host 启停、Task 与资源所有权、待写入数据处理、flush、存储关闭及失败行为。
- 明确统一控制/查询能力与独立 Storage 使用的边界、实时观察与已保存事实的区别。
- 不承担 Worker 创建、分布式协调或上层服务生命周期。

### 1.6 统一数据模型与数据生命周期

- 汇总并核对前述 Workflow、Invocation、Result、Checkpoint、Runtime Event、User Event 的记录范围、关联、产生与更新时机、查询、保留及释放要求。
- 确定复用 Core 公开类型与 Host 自定义记录的边界，整理原生对象、稳定历史、持久化数据及编码需求；明确所需类型、缺失与 None、复合 Key 和引用语义。
- 评估 Runtime/User Event、Checkpoint、Result 之间及多个 Checkpoint 之间的内容重复，以及 Agent Message、Tool Result、图片/大型二进制等业务值需求。比较普通编码、压缩、内容寻址或独立 Content Storage 的必要性；不预设 Artifact Store 或强制对象引用方案。
- 形成 Phase 2 所需功能契约和数据需求；尚未确认的事项明确记录，不用存储便利性反向限制合法功能。

阶段出口：功能域的关键语义、数据关系与访问模式已经负责人确认并写入 DESIGN、必要的 DECISIONS；仍有影响 Phase 2 的问题应先确认。Phase 1 的设计不等于实现或验收。

## 5. Phase 2 — Codec & Storage

目标：依据 Phase 1 已确认的功能与数据需求，设计和实现可独立使用的数据基础设施。具体实现要求及验收标准在各子阶段开始前确认。

### 2.1 Codec

- 根据实际数据类型、结构、引用及使用需求设计 Host 默认 Codec 的 API、格式、类型支持、扩展和失败语义。
- 保留 Core 原生数据契约，不要求所有消费路径编码；不预设复杂通用序列化框架。内容共享/去重仅在 Phase 1.6 明确需求后进入相应设计。

### 2.2 Storage Contract 与数据所有权

- 确定记录读写、查询、分页、过滤、删除、批量操作、事务与资源生命周期契约。
- 明确历史一致性、原生引用与编码/隔离边界、查询结果所有权及错误处理；考虑 Phase 3 的写入/订阅需求。
- 考虑产品扩展数据库表和事务的方式，不提前建设复杂通用数据库抽象。

### 2.3 MemoryStorage

- 实现默认 MemoryStorage 和查询，验证历史默认保留、显式清理、业务对象与所有权契约。
- 作为后续实现的行为对照，差异以已确认的存储契约为准。

### 2.4 DatabaseStorage

- 基于 SQLAlchemy ORM，支持 SQLite / PostgreSQL。
- 依据功能数据模型和访问模式确定表结构、索引、连接、事务、读写与批量写入。
- 不在本阶段实现自动缓冲或后台 Event Writer；数据库模式不要求完整内存历史副本。

## 6. Phase 3 — Events Implementation

目标：实现 Phase 1.3 的 Event 功能契约并组合 Phase 2 的存储能力。实现细节及验收标准须确认，不改变既有 Core 语义。

### 3.1 Event Handler 与分发

- 接入 Core 独立 Handler 与 runtime_event_level，支持各自配置、Storage 交付及外部消费者；先以 MemoryStorage 验证行为。
- 覆盖构造期间交付、按需采集、同步 Handler 异常隔离与独立序号。

### 3.2 Buffer 与 Writer

- 落实编码/隔离时机、Writer 并发、批量、Buffer 上限、Backpressure、错误、重试及 flush 契约。
- 实现数据库批量写入与提交后的临时数据释放。

### 3.3 实时订阅与历史查询一致性

- 实现已确认的实时交付、历史查询、增量查询、断线重连与订阅取消语义，支撑未来 Server、CLI、Agent App，不引入分布式消息总线。

### 3.4 Event 性能验证

- 正式验证高频 Stream、Map、多 Invocation、写入性能、积压、内存驻留和释放、失败与关闭行为。
- 记录可复现基准、实际结果与限制。

## 7. Phase 4 — Host Implementation

目标：组合 Registry、Storage、Events，形成可嵌入的单 Worker Host SDK，按 Phase 1 已确认的语义实现。

### 4.1 Workflow Registry

按 DESIGN §7 完成 Registry 全部契约。复用 Phase 1.1 先行实现，补齐 Storage 集成、历史查询、跨重启一致性及完整 Host 生命周期；不提供注销接口。Core Group Metadata 依赖已满足。开始实施前形成剩余 Phase 4.1 requirements。

### 4.2 Invocation、Task、Result 与执行控制

实现创建、持有、运行、后台执行、等待、查询、结果保存和执行控制，管理 Host 执行所有权，不重复 Core 状态机。

### 4.3 Checkpoint、Recovery 与 Residency

实现稳定边界原生 Checkpoint 提取、编码保存、读取解码、Load/Unload、恢复与终态对象释放；按已确认契约处理错误和历史关联。

### 4.4 Lifecycle 与统一 Query API

实现 Host 启停、Task 与资源管理、flush 与关闭协调，完善 Registry、实时 Invocation、历史记录、Event、Result、Checkpoint 的查询。生命周期约束在前置阶段即须遵守，本阶段整体收口。

## 8. Phase 5 — Integration & Performance

目标：完成 Host 全模块集成与最终验收，不提前实现上层产品。

- Memory：历史保留、显式清理与长时间运行。
- SQLite / PostgreSQL：写入性能、并发读取、连接及事务行为。
- Events：高频 Stream、Map、多 Invocation、缓冲积压与释放。
- Residency：活跃、挂起、卸载及终态对象的驻留与释放。
- Recovery：稳定边界 Checkpoint 的跨进程保存、加载与继续执行。
- Reliability：编码或写入异常、关闭、重启及明确的持久化完成边界。
- Integration：模拟未来 Server、CLI 与 Evaluation 的控制、查询和数据消费，不实现其产品功能。

按根 AGENTS.md 完成适用的 Package、隔离及 Workspace 测试、Lint、Format、Build 和可复现 Benchmark，记录实际结果、基线与限制。正式验收及合并 main 须经负责人确认。

## 9. 范围约束与文档维护

- Host 仅提供创建、查询、控制和等待多个 Invocation 的通用能力；不内置父子关系、Spawn/Await 编排协议或跨 Worker 路由。
- Session、Conversation、LLM/Tool/Skills、用户权限、Cron、Worker 与分布式调度、Server、CLI、UI、Evaluation 均不属于本路线图。Artifact Store 和自动故障恢复不作为已确认功能；内容去重需求在 1.6 评估，不引入 Event Replay 恢复。
- 不等待整个 Phase 结束才落文档。每个重要功能或数据语义获得负责人确认后，及时更新 DESIGN，必要时追加 DECISIONS；明确标记未决提案。
- 进入每个实现阶段前，根据已确认设计创建对应 requirements，明确增量范围与验收标准。ROADMAP 记录范围、进度与验收，不替代功能契约。Phase 1 原则上为设计阶段；只实施负责人明确授权且已形成 requirements 的独立范围，不因路线图更新而授权其他生产代码。
- Coding Agent 记录实现与验证报告，Plan/Review Agent 维护路线图；仅负责人确认后标记验收。保留历史要求、审查和报告，不用新设计重写历史证据。
