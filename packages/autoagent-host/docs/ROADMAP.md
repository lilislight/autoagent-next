# AutoAgent Host — 开发路线图

## 1. 当前状态

Host 独立开发分支 `host`，基于 main 提交 `227171c41b5fe71ef22320b78a3e7cc876987bb6`，Core 已验收。整体功能范围见 [DESIGN](DESIGN.md)，决策见 [DECISIONS](DECISIONS.md)。

工程骨架已提交（`767de6a`），Workspace lockfile 已更新（`29c1749`）。本地 worktree、构建和测试结果尚未独立核验。尚无 Host 功能实现。Core DEC-038 已验收；main `eca12dd941381ff78f6e52a8b0f382b7534ce904` 已经 [PR #7](https://github.com/lilislight/autoagent-next/pull/7) 合入 host（`9e3369599d3e9180048e8e0b31f2ce52553cef8f`）。已核对合并后的 Core 公共接口及分支包含关系；未在本轮执行测试或构建。Host 以原生 Checkpoint/独立同步 Handler 为当前基线，见 DESIGN §4、DECISIONS HD-004。

本路线图的阶段划分已经负责人确认。下一步进入 Phase 1.1 详细设计；具体功能契约、实现要求和验收标准须在对应阶段开始前确认。路线图本身不授权未确定功能的实现。

## 2. 阶段总览

| Phase | 内容 | 状态 |
| --- | --- | --- |
| 0 | Initialization | 工程骨架和 lockfile 已提交 |
| 1.1 | Storage 数据模型与存储契约 | 下一步：详细设计 |
| 1.2 | MemoryStorage | 待设计与实现 |
| 1.3 | DatabaseStorage | 待设计与实现 |
| 2.1 | Event Handler 与事件分发 | 待设计与实现 |
| 2.2 | Buffer 与数据库 Writer | 待设计与实现 |
| 2.3 | 实时订阅与查询一致性 | 待设计与实现 |
| 3 | Workflow Registry | 待设计与实现 |
| 4.1 | Invocation 管理与控制 | 待设计与实现 |
| 4.2 | 恢复与驻留管理 | 待设计与实现 |
| 4.3 | Host 生命周期与统一查询 | 待设计与实现 |
| 5 | Integration & Performance | 待实施 |

## 3. Phase 0 — Initialization

建立独立开发分支、Package 骨架、Workspace 配置和基础设计文档。遵循独立 Package 分支及 main 集成规则。工程初始化不引入数据库依赖或未确认的功能实现。

## 4. Phase 1 — Storage

目标：建立独立可用的标准执行数据存储能力，作为 Events 和 Host Management 的基础。

### 1.1 数据模型与 Storage 契约

- 确定 Workflow、Invocation、Result、Checkpoint、Runtime Event、User Event 的记录范围、关联及数据所有权。
- 确定复用 Core 类型与 Host 自定义记录的边界，明确原生对象与编码数据的处理方式。
- 确定读写、查询、分页、过滤、删除、序列化及资源生命周期契约；设计 Host 默认 Codec 的接口、格式、类型支持及扩展边界，不要求 Memory 或其他原生消费路径强制编码。
- 考虑 Phase 2 的事件交付与批量写入需求，以及产品扩展数据库表和事务的方式；不提前建设复杂的通用数据库抽象。
- 根据新 Core 接口，优先讨论 Codec 类型与引用语义、记录所有权、独立 Event 序号及索引、Checkpoint 与 Result 的不同契约。内容去重/Artifact 只作为待评估问题，不引入未批准的系统。

### 1.2 MemoryStorage

- 实现默认内存存储和基本查询，验证历史保留、显式清理及任意 Python 对象的处理。
- 作为后续存储实现的基础行为对照，具体差异以已确认契约为准。

### 1.3 DatabaseStorage

- 基于 SQLAlchemy ORM 支持 SQLite 与 PostgreSQL。
- 实现表结构、索引、连接、事务、基础读写和批量写入能力。
- 不在本阶段实现自动缓冲或后台 Event Writer。

## 5. Phase 2 — Events

目标：对接 Core 独立同步 Event Handler，建立高性能、可观测的事件交付、持久化及订阅能力。

### 2.1 Event Handler 与事件分发

- 接入 Core 的独立 runtime_event_handler、user_event_handler 及 runtime_event_level，支持各自配置、Storage 交付及外部消费者；具体分发机制由 Host 实现。
- 先以 MemoryStorage 验证交付行为，不改变 Core Event 契约；考虑构造期间 Event、同步 Handler 异常隔离、序号空洞及无 Handler 时不采集。

### 2.2 Buffer 与数据库 Writer

- 确定编码时机、Writer 并发模型、批量条件、Buffer 上限、Backpressure、异常处理、重试及 flush 语义。
- 实现数据库事件写入和提交后的临时数据释放，不要求完整内存历史副本。
- 进行正式性能、积压与内存驻留 Benchmark；比较适用的写入方案，验证失败及关闭行为。

### 2.3 实时订阅与查询一致性

- 确定并实现实时交付、已保存历史、增量查询、断线重连和订阅取消的语义。
- 支撑未来 Server、CLI 与 Agent App 的事件消费，不引入分布式消息总线。

## 6. Phase 3 — Workflow Registry

目标：管理可执行 Workflow 定义及历史结构信息。

- 实现注册、注销、查询、ID + Version 管理、编译缓存和 Storage 集成。
- 确定 Graph Metadata 的内容，包括节点、边、Loop、SubWorkflow、Operator Contract 等适用的结构信息，支撑 UI、CLI 与开发调试。
- 区分可执行 Workflow/IR 与持久化元数据；不负责代码部署、分发及自动版本迁移。

## 7. Phase 4 — Host Management

目标：组合 Registry、Storage 和 Events，形成可嵌入、面向单 Worker 的完整 Host SDK。

### 4.1 Invocation 管理与控制

- 实现 Invocation 创建、持有、查询、运行、后台执行、等待结果及 Task 管理。
- 基于 Core 提供 Run、Pause、Cancel、Respond、Resume 等控制能力，管理当前 Host 的执行所有权。
- 建立基本 Host 生命周期；不重复实现 Core 状态机。

### 4.2 恢复与驻留管理

- 实现稳定边界原生 Checkpoint 提取、外部编码保存、读取解码、Load/Unload 及终态 Invocation 对象释放；不经过 Event Handler。
- 确定恢复、保存和卸载失败的行为，保留历史记录，不产生第二套 RuntimeState；明确旧 Checkpoint 与既存历史的关系，以及终态结果不使用 Checkpoint。当前 Core 无 Fork API，不在此阶段自行补出该语义。
- 暂不内置自动卸载、LRU 或定时清理策略。

### 4.3 Host 生命周期与统一查询

- 完善 Host 启停、Task 与资源管理、待写入数据处理、存储关闭及 flush 协调。
- 完善可执行 Registry、实时 Invocation、历史记录、Event、Result 与 Checkpoint 的查询接口，明确实时状态和已保存事实的区别。
- 生命周期约束从 4.1 开始设计，本阶段负责整体收口。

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

## 9. 范围约束与阶段管理

- Host 仅提供创建、查询、控制和等待多个 Invocation 的通用能力；不内置父子关系、Spawn/Await 编排协议或跨 Worker 路由。
- Session、Conversation、LLM/Tool/Skills、用户权限、Cron、Worker 与分布式调度、Server、CLI、UI、Evaluation 均不属于本路线图。Artifact Store 和自动故障恢复按未来实际需求另行讨论；不引入 Event Replay 恢复。
- 每阶段详细设计确认后，先更新 DESIGN、必要的 DECISIONS 及对应 requirements，再进入实现。ROADMAP 只记录范围、进度与验收状态；不替代详细功能契约。
- Coding Agent 记录实现与验证报告，Plan/Review Agent 维护路线图；仅负责人确认后标记验收。
