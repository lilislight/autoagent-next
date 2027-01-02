# AutoAgent Host — 设计决策

## HD-001 — 独立 Worker 运行管理 SDK

**状态：总体方向已确认。**

Host 与 Core、Agent 分包，依赖 Core，不依赖 Agent、Server 或 UI。Registry、Invocation、Storage、Events、Query、Lifecycle 属于 Host 的逻辑职责。Host 面向单 Worker；不承担跨 Worker 调度、Session、用户或产品业务。

原因：本地工具、独立应用与未来平台都可复用标准执行管理和执行数据能力，而不必引入 HTTP 或产品框架。

## HD-002 — Storage 与 Host 同包

**状态：总体方向已确认，详细契约待讨论。**

> 2026-12-31 修订：默认存储、Registry 可见性与应用查询入口以 HD-018 至 HD-020 为准。

Storage 保持独立功能边界和独立使用能力，暂不拆包。默认 Memory 模式保留历史；数据库方向为 SQLAlchemy ORM，支持 SQLite/PostgreSQL。数据库模式不需要完整内存历史副本。执行对象驻留、Event 写入缓冲与历史记录保留分开管理。Checkpoint 与两种 Event 各自独立，不继承 V2 State Operation / Recovery Journal。

原因：复用标准数据能力而不过度拆包，避免 V2 中运行聚合与数据库副本的耦合。

Memory 对象所有权、Writer/Buffer、异常处理与查询一致性等具体机制尚未确认。

## HD-003 — 独立 Package 分支与 main 集成

**状态：负责人已确认。**

Host 分支从已验收 Core 合入后的 main 创建。各 Package 独立开发并在验收后合并回 main；其他 Package 通过 main 同步已验收能力，不直接合并其他开发分支。Host 的开发基线为 `227171c41b5fe71ef22320b78a3e7cc876987bb6`。本次只初始化工程，不实施未确认的功能。

## HD-004 — 原生 Core 数据与 Host 序列化边界

**状态：边界已确认，Core DEC-038 已验收并同步至 host，Host Codec 详细契约待讨论。**

Core 负责其私有运行结构转换、Checkpoint 提取/重建及原生 Event 生成；Host 默认提供统一 Codec，负责需要的公开 Core 数据和业务数据编解码，独立同步 Runtime/User Event Handler 负责消费入口，Checkpoint 仍由 Host 主动获取。具体 Sink、Buffer、分发、持久化与引用隔离均在 Core 之外；不预设所有路径必须编码，不在本决策选定格式、注册 API 或存储策略。

原因：序列化是存储与传输边界，不属于 Runtime；独立 Callable 允许两种 Event 各自消费而不要求 Core 管理分发。需要历史一致性时在同步交付或稳定边界内编码/隔离，延迟处理责任由外部承担。

依赖：[Core External Interface Simplification](https://github.com/lilislight/autoagent-next/blob/728febe55853bc23595ccb653a2343b85bac6093/packages/autoagent-core/docs/requirements/CORE-EXTERNAL-INTERFACE.md)；按 HD-003 仅在 Core 验收合入 main 后同步代码与 Core 文档。本次不实现 Host 功能。

同步记录（2026-12-13）：main `eca12dd941381ff78f6e52a8b0f382b7534ce904` 经 [PR #7](https://github.com/lilislight/autoagent-next/pull/7) 合入 host，merge `9e3369599d3e9180048e8e0b31f2ce52553cef8f`。本次仅同步已验收 Core 与更新文档状态，不新增 Host 功能决策或授权实现。

## HD-005 — 功能设计先行，基础设施先实现

**状态：已被 HD-010 替代（2026-12-27）；原确认于 2026-12-13。**

将原先先详细设计 Storage 的路线调整为：Phase 1 先完成 Workflow Registry、Invocation/Task/Result、Events、Checkpoint/Recovery/Residency、Lifecycle 与统一数据模型的功能设计；Phase 2 再设计并实现 Codec、Storage Contract、MemoryStorage、DatabaseStorage；Phase 3 实现 Events；Phase 4 实现 Host 管理；Phase 5 集成与性能验收。具体阶段见 [ROADMAP](ROADMAP.md)。

原因：Codec 的类型/结构/引用需求，Storage 的表、索引、读写及事务契约均依赖真实功能数据和访问模式。先独立设计 Storage 容易引入猜测性抽象，或为持久化方便反向限制功能。自顶向下设计、自底向上实现可以保留合理的工程依赖顺序。

影响：替代原 Storage-first 详细设计路线，但不改变 HD-001 至 HD-004 已确认的功能边界、独立 Storage 能力或 Core 原生数据契约。内容去重/Artifact 在统一数据模型阶段评估，不预先承诺具体方案。Phase 1 仅设计，不编写生产代码；每项重要设计确认后及时写入 DESIGN 与必要的 DECISIONS，进入实现前形成 requirements，不等待长会话结束。

## HD-006 — Registry 不隐式替换或注销

**状态：已确认（2026-12-16）；版本与 Metadata 收口见 HD-007。**

当前 Registry 重复注册报错，不自动替换；暂不提供注销。通常由 Host 启动时注册，随 Host 生命周期结束。支持运行中新增 Workflow（例如 Agent 生成并由外部加载的 Workflow 对象），不因此引入代码加载、部署或注销功能。

Workflow Metadata 与入口输入表单参考 V2 UI，尽可能提供展示所需描述并去除冗余及不再适用的旧 Core 字段。具体契约见 DESIGN §7 与 HD-007。

## HD-007 — Workflow Registry 版本与描述数据收口

**状态：Phase 1.1 功能设计收口（2026-12-16）；独立实现已正式验收（2026-12-18，见 HD-008/009），完整实现待 Phase 4.1；Core Group 支持已验收并经 main 同步。**

采用 Core 的 Workflow ID + Version，不额外引入 V2 自动 Revision；版本由开发者负责，多个版本可以共存。当前注册重复报错；历史版本重新注册不等同于重复，历史 Metadata 不覆盖。V2 Revision 基于定义描述 Hash，不能证明 Python 实现相同，因此不增加独立恢复身份或指纹机制。结构冲突检查的精确范围与格式演进留待统一数据模型和 Storage 设计。

注册 Workflow 或 IR，编译结果驻留并共享；仅持久化可查询的描述信息，不保存可执行代码。保留 V2 的 Graph/Inspector/输入编辑能力，裁剪旧 Core 功能和重复描述；查询视图不预设物理存储。入口 Schema 根据实际入口语义提取，不作为原生执行的强制类型限制。

SubWorkflow 分组由 Core Compiler 输出真实归属，Host 不猜测节点前缀。Core 变更按独立分支验收后经 main 同步。具体功能数据与查询边界见 DESIGN §7。Phase 1.2 继续 Invocation、Task、Result 与执行控制，外部输入转换与 Schema 扩展可在该阶段讨论。此次不授权 Host 生产实现。

## HD-008 — Registry 独立部分先行实施

**状态：2026-12-17 负责人允许先行开发 Phase 1.1；2026-12-18 独立实现已正式验收，见 HD-009。**

对 HD-005 的实施顺序作局部例外：先开发已确认且无 Storage 依赖的 Registry（编译共享、当前注册项、Metadata/Entry Schema 提取与查询），见 [PHASE1.1](requirements/PHASE1.1.md)。不提前确定 Codec、Storage Contract 或构建临时 Storage，历史与完整生命周期集成留在 Phase 4.1；不改变 HD-006/007 的最终语义。后续设计阶段顺序暂维持，是否进一步调整开发节奏待负责人确认。

## HD-009 — Phase 1.1 直接重写，描述能力保持最小

**状态：负责人于 2026-12-17 确认重写；2026-12-18 正式验收通过。**

首次实现审查发现 Schema fallback、类型名称提取可能阻止合法 Core Workflow 注册，部分组合 Schema 引用断裂，且 DTO、freeze/thaw 和类型推断复杂度偏高。负责人要求不再对旧实现逐项补丁，直接依据明确需求重写。保留 HD-006/007/008 功能语义；旧 API、DTO、文件结构不是兼容基线。

Registry 以简单注册映射为基础，Metadata 优先普通 JSON 兼容结构、语义只读；查询同源，不建立通用冻结/序列化/类型框架。Schema 由 TypeAdapter 生成完整类型，失败安全降级，不自行递归解析或组合复杂子 Schema；Map 保留数组形状，未知类型无需精细显示。实现范围、非范围和验收以更新后的 [PHASE1.1](requirements/PHASE1.1.md) 为准。首次实现及审查作为历史证据保留；R1/R2/R3 的正确性目标仍适用，保留旧部分 Schema 的实现建议已被重写要求替代。

2026-12-18 负责人确认验收。重写及后续 P1/P2 修复经过独立复验，采用单份静态 Metadata 和 Pydantic 整体 Schema 生成，未知描述局部降级。验收范围及证据见 [Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)。HD-006/007/008/009 的功能语义保持有效。

## HD-010 — 聚焦四大组件与纵向 6 阶段递进路线

> HD-015 已调整查询边界及 Phase 3 交付范围，保留原决策供追溯。

**状态：负责人已确认（2026-12-27）；替代 HD-005 的大瀑布阶段顺序。**

将 Host 的功能组织与开发节奏调整为更清晰、反馈更快的纵向闭环：

1. **明确核心定位与四大高内聚组件**：Host 是面向单进程 / 单 Worker 的“执行托管容器 + 标准执行数据层”，收敛为 `Registry & Metadata`、`Runtime / Execution Manager`、`Event Pipeline`、`Codec & Storage` 四块核心组件；`Query` 作为驻留态与历史态的统一只读视图、`Lifecycle` 作为跨组件启停与关闭协调，不再拆分为独立子系统。
2. **明确与 Core / Agent 的单向关系**：`autoagent-host` 仅依赖 `autoagent-core`，不依赖 `autoagent-agent`；`autoagent-agent`（Phase 1–8 已验收）同样仅依赖 `autoagent-core`。上层应用（CLI、Local Server、Coding Agent、Platform Worker）组合 `host` 与 `agent`，同时 `agent_workflow` 作为 Host 各阶段最真实的端到端验证负载（验证 `bindings`、大 `Result.context`、`Suspension`/`Checkpoint` 恢复及高频流式 `UserEvent`）。
3. **重排为 6 个纵向阶段**（详见 [ROADMAP](ROADMAP.md)）：
   - Phase 1：Workflow Registry（进程内，已正式验收，沿用原 Phase 1.1 验收基线）；
   - Phase 2：进程内 Host 运行时闭环（Invocation 托管、前后台 Task 驱动、控制透传、`bindings`、实时事件订阅与优雅关闭）；
   - Phase 3：统一数据模型、Codec 与 MemoryStorage（落地 5 类标准记录、默认 Codec、`Storage` 契约、Checkpoint/Unload/Load 恢复闭环、终态释放与 Registry 历史留存）；
   - Phase 4：DatabaseStorage（基于 SQLAlchemy ORM 支持 SQLite / PostgreSQL）；
   - Phase 5：异步 Event 管线与一致性观测（同步边界编码隔离、Buffer/批量 Writer、Backpressure、flush、历史+实时衔接及性能验证）；
   - Phase 6：跨包集成与最终验收。
4. **Phase 2 实施前架构前提**：在进入 Phase 2 编码前先行拍板 Host 对外 API 的同步 / 异步边界，确保 Phase 3–5 接入异步数据库与异步 Event Writer 时均为纯增量扩展，不破坏既有公开签名。
5. **同步 Core 基线**：纳入已验收并同步至 `host` 的 Core DEC-042（`Invocation Runtime Bindings`，Core 验收提交 `0cdc526`）。

原因：原 HD-005 将全部 6 域纸面设计、Codec/Storage、异步 Event 管线全部前置在能跑通第一条 Workflow 之前，反馈环过长且 Phase 1 与 Phase 4 目录镜像重复。随着 Core（含 DEC-042）与 Agent（Phase 1–8）均已验收，先在内存跑通真实运行时闭环，再用真实运行数据收敛统一数据模型、Codec 与 Storage，既避免了脱离场景拍脑袋定表结构，又能更早暴露并发、控制与事件语义问题。

影响：替代 HD-005 的阶段拆分与实现顺序，不改变 HD-001 至 HD-004 已确认的包边界与独立 Storage 定位，亦不改变 HD-006 至 HD-009 已验收的 Registry 功能语义与历史证据。每个阶段仍遵守“先确认设计并形成 requirements，再编写生产代码，经独立审查与负责人确认后验收”的原则。

## HD-011 — 全异步公开边界与 Phase 2 运行时闭环收口

> 后台执行、快速失败及等待约定由 HD-013 修订。

> 2026-12-31 修订：默认存储、Registry 可见性与应用查询入口以 HD-018 至 HD-020 为准。

**状态：负责人已确认（2026-12-28）；补充并细化 HD-010 的 Phase 2 / Phase 5 边界。**

在进入 Phase 2 实施前，确定以下架构前提与功能范围：

1. **统一全 `async` 存储与公开操作边界**：
   - 后续 Phase 3/4 的 `Storage` 协议统一为全 `async`（`MemoryStorage` 与基于 SQLAlchemy 2.0 `AsyncEngine`/`AsyncSession` 的 `DatabaseStorage` 共用一套异步契约），不维护同步/异步双套 Storage。
   - `Host` 对外所有涉及状态变更、执行控制、生命周期协调或未来会触及 Storage I/O 的方法一律采用 `async def`（包括工作流注册 `register` 与提交回复 `respond`）；仅对象构造、纯内存只读属性以及与 Core 保持一致的 `watch`（返回 `AsyncIterator`）保持同步入口。独立使用的 Phase 1 `WorkflowRegistry` 保持纯同步不变。
2. **Phase 2 暂不做事件推流，专注纯内存多任务托管**：
   - 将 Core 的 RuntimeEvent / UserEvent 回调接入与进程内实时事件订阅整体从 Phase 2 移出，统一归入 Phase 5（Event 管线阶段）与缓冲、批量落盘及历史衔接一并设计与实施。
   - Phase 2 聚焦于直接基于 Core 能力的进程内多任务运行托管：Host 启停与优雅关闭、工作流注册与静态查询复用、任务创建与 `bindings` 注入、前后台运行与等待、控制原语透传、轻量摘要/列表查询、单任务结果与 `watch` 观察。
3. **确认 Phase 2 关键行为取舍**：
   - **后台启动与原子后台恢复合并**：提供统一的后台运行入口——不传回复时后台启动，传入回复时直接调用 Core 原子 `resume` 放入后台任务；启动时校验非法控制状态并立即报错，不将同步控制错误吞进后台任务。
   - **版本号解析规则**：创建任务时若对应 `workflow_id` 仅注册了单个版本允许省略版本号；若已注册多个版本则必须显式指定版本号，避免隐式选错版本。
   - **等待语义与取消隔离**：对当前无活跃驱动的任务（刚创建未启动、已暂停、已挂起或已终态）调用等待时直接返回当前结果快照而不死等；取消外部等待协程绝不连带取消后台运行中的任务。
   - **优雅关闭策略**：关闭 Host 时立即拒绝新操作，仅对当前存在活跃驱动的任务发起取消并等待其进入终态；对处于暂停或挂起状态且无活跃驱动的任务不强行取消（为后续持久化重启保留语义）；Phase 2 无 Storage 期间终态任务轻量驻留项保留在内存供查询直至关闭 Host 时统一释放。

原因：提前锁定全 `async` 边界，确保 Phase 3–5 接入 MemoryStorage、DatabaseStorage 与异步 Event 管线时均为纯增量演进、零公开签名破坏；将事件推流剥离出 Phase 2，避免在尚未确立事件与存储整体模型前提前引入两套事件分发逻辑，使 Phase 2 范围更纯净、反馈更快。

影响：微调 HD-010 中 Phase 2 与 Phase 5 的功能切分（事件订阅移至 Phase 5），不改变 HD-001 至 HD-009 已确认的总体定位与 Phase 1 验收成果。具体契约写入 [DESIGN §8](DESIGN.md#8-host-运行时托管phase-2-已确认契约)，实施范围以 [PHASE2](requirements/PHASE2.md) 为准。

## HD-012 — 驱动所有权与观察生命周期

> 前台驱动托管、取消隔离范围及异常替换时机由 HD-013 修订。

2026-12-29。补充 HD-011，取代其中“当前结果快照”的表述。范围和公开接口保持不变，现行契约见 [DESIGN §8](DESIGN.md#8-host-运行时托管phase-2-已确认契约) 和 [Phase 2 需求](requirements/PHASE2.md)。

- 并行分支可在整体 running 时等待审批。按活跃槽位一律拒绝 resume 会阻断合法操作，因此 Core 决定响应准入，Host 仅维护单一驱动及其等待者。后台启动以 Core 受理为界。
- 调用者可能超时或断开连接。Host 持有驱动，隔离等待取消，并保留已受理驱动抛出的异常，使 wait 的行为不依赖清槽时机。
- 直接交出 Core 迭代器会使暂停或挂起任务的观察者在关闭时无限等待。Host 管理订阅结束，保留 Core 结果的实时视图与边界语义，无需引入事件管线。
- Core 无法检查纯 Host 操作的 Loop 归属，也无法回滚外部 Registry 的半批注册。Host 负责自身 Loop 校验和初始批次原子发布。

## HD-013 — Host 后台提交与等待（2026-12-29）

负责人确认。替代 HD-011、HD-012 中冲突的执行条款。保留观察生命周期、Registry 和其他阶段边界。

原 launch 同时负责后台调度、原子恢复与确认 Core 受理。审查发现 Host 再次遍历回复时可能在审批已生效后报告失败。将后台提交限定为调度一次 run，删除 launch 与受理推断。无需改变 Core 或接入 Runtime Event。

- submit 只按后台 Task 是否完成决定复用或新建，返回 None。调用者通过 ID 操作，避免泄露原生 Task 的取消权限。
- wait 隔离等待者取消，传播本次后台结果或异常。代价是提交成功不保证 Core 已开始执行，紧接的控制请求可能先到达 Core。
- 前台调用直接遵循 Core。运行中的 respond 和 resume 不受后台槽位限制。取消后台原子恢复入口，仍通过 resume 提供原子恢复。respond 后再 submit 是两次独立操作。

实施与复验以 [Phase 2](requirements/PHASE2.md) 最新条款为准。

## HD-014 — 执行历史与 Invocation 级保存配置

2026-12-30 · Phase 3 部分设计确认，未实施。见 [Phase 3 需求](requirements/PHASE3.md)。

- 同一 Invocation 的基本信息与最新结果具有相同身份，合并为一个逻辑记录。列表按需投影，历史过程和恢复点分别由事件与 Checkpoint 表达。
- 内存与数据库历史均需隔离后续修改。无需历史的调用方可显式关闭 Storage，继续使用原生对象。存储介质与保存范围分别选择。
- 同一 Workflow 的调试和普通调用可能需要不同数据量。仅在创建 Invocation 时接受 StorageOptions。Context 常包含临时工作数据或已有 Session 保存的副本，默认不保存。其他可选字段默认值后由 HD-015 确认。
- 生成详细 Trace 与保存 Trace 是独立需求。runtime_event_level 保持独立，事件历史过滤不改变实时消费。Core DEC-043 已提供 UserEvent 逐条声明。

## HD-015 — 独立交付数据层，推迟 Host 生命周期集成

2026-12-30 · 负责人已确认设计，尚未实施。调整 HD-010 的查询与分期，补全 HD-014。见 [Phase 3](requirements/PHASE3.md)。

> 2026-12-31 修订：默认存储、Registry 可见性与应用查询入口以 HD-018 至 HD-020 为准。

- 驻留状态可领先于最近一次稳定边界。Host 和 Storage 各自提供查询，Server 按需组合。终态暂时驻留。挂起信息可展示，恢复快照单独按需保存。Input、Outputs 和两类事件默认开启，Context 默认关闭。
- 历史查看不要求安装业务类，恢复执行则要保留共享引用。统一 Codec 通过 strict 表达恢复要求，允许自动或显式指定类型解码。将同一列表拆成多个副本会使恢复后的输出正确但 Context 错误，须纳入验收。
- 采用明确的异步业务方法，免去通用查询语言。Invocation 部分更新可避免重复写入 Input。游标用于普通列表，两类事件各自按序号查询。写入边界不同，先保证每次调用原子性，不引入跨方法事务。
- 先交付 Record 与 Codec，再交付 Storage 与 MemoryStorage，最后用真实 Core 和 Agent 数据验证。避免把失败传播、旧快照冲突与并发卸载混入数据层。生命周期集成单独设计，存储失败不能将已成功的业务执行改判为失败。

## HD-016 — 明确恢复信任边界、存储一致性与集成次序

2026-12-30 · 设计已确认，补充 HD-015。见 [Phase 3](requirements/PHASE3.md) 与 [路线图](ROADMAP.md)。

- 自动恢复免逐类注册，不以载荷中的类名作为导入授权。默认仅解析支持的内置类型及已加载且允许恢复的应用类型，提供可选可信模块范围和显式目标类型。展示可展开引用，无须加载应用。Pydantic 导出与重建都可能复制容器，严格往返须验证对象间的引用关系。
- 独立存取和共享事件批次可能早于关联记录写入，因此不强制跨记录外键前置检查。允许单批混合多个 Invocation 的同类事件，任何冲突都回滚整批。历史 Workflow 同版本同结构重复保存幂等，其他新增键冲突显式失败。
- 记录字段状态与部分更新意图分开表达。按创建时间和唯一 ID 排列 Invocation，避免更新状态改变翻页位置。两个事件通道继续各自按序号检索。
- Phase 4.1 先在内存后端接入 Host 生命周期，4.2 实现数据库，4.3 验证重启恢复、一致性与性能。这样可以先独立验证生命周期行为，再检查数据库差异。Phase 3 不提前接入 Host。

## HD-017 — 分开处理输入构造与快照恢复

2026-12-30 · 负责人确认修复方向，实施待复验。见 [Phase 3 二次审查](reviews/PHASE3-REVIEW-R2.md)。

- 真实快照复验发现重复初始化会向共享列表追加数据，重新解析别名会覆盖字段，按注解转换值会损失整数精度。执行成功和字段相等都不足以证明恢复保真。
- 保留单一 Codec。普通 JSON 按请求创建业务对象，已编码模型快照恢复已完成状态。保留准入、结构和必要约束检查，禁止将校验产生的转换结果覆盖原值。清理重复校验和转换逻辑，不另建通用类型系统。

## HD-018 — Host 统一应用入口

2026-12-31 · 已确认，待实施。见 [Phase 4.1.1](requirements/PHASE4.1.1.md)。

Server、CLI 与 Agent App 通过 Host 操作托管资源。移除公开 Registry 注入、属性和顶层导出，不公开组件实例或另设历史入口。Storage 和 Codec 保留独立构造、扩展能力。展示层自行处理数据转换，Host 不转发 Codec 方法。

## HD-019 — 可选历史与按用途查询

2026-12-31 · 已确认。修订 HD-002、HD-014、HD-015 的相关约定。

默认无 Storage，执行路径只保留原生对象，无自动编解码。显式 MemoryStorage 才保留内存历史。Host 统一查询当前和历史摘要，运行能力由本地注册或驻留事实决定。原生结果及观察不回查历史。4.1.1 只接入 Workflow。

## HD-020 — Workflow 定义归属与版本选择

2026-12-31 · 已确认，待实施。修订 HD-011 的注册与静态查询入口。

定义由调用方维护，Host 内部复用编译后的 IR 和静态 Metadata。注册先通过本地唯一性检查，配置存储时再由单次保存判断历史兼容性，成功后发布。同键当前重复报错，历史同结构可重用。列表和详情覆盖当前及历史，创建 Invocation 只解析当前版本。两个范围各自要求省略版本时候选唯一，不推断最新版本。

## HD-021 — Invocation 保存时机和写入责任

2026-12-31 · 已确认，待实施。补充 HD-014 至 HD-016，见 [Phase 4.1.2](requirements/PHASE4.1.2.md)。

Host 决定保存内容和时机，Storage 决定如何落库。创建先存后发布。稳定边界同步编码、按 ID 顺序保存，多个等待方共享一次保存。额外写 running 既增加写入，也无法证明重启后仍在执行。稳定态 respond 会修改公开挂起集合，故局部更新。业务已发生时保留其真实结论并独立报告保存失败。

## HD-022 — Invocation 当前信息与历史详情

2026-12-31 · 已确认，待实施。细化 HD-019。

统一列表按驻留优先去重后筛选，避免旧状态重现。详情顶层描述当前可知状态，显式请求的 data 自带历史状态与时间。这样无需在查询时编码整个运行中对象，也能识别历史落后。原生结果和实时观察只服务驻留实例。

## HD-023 — 原生快照与持久化恢复入口

2027-01-02 · 已确认，待实施。见 [Phase 4.1.3](requirements/PHASE4.1.3.md)。

保留原生 checkpoint 和显式保存。无存储时由调用方管理原生快照与时效。有存储时 load 仅接受 checkpoint_id，避免通过缺少 Host 进度信息的原生 dict 绕过校验。列表不解码。明确获取单份快照时允许解码，读取权限与恢复资格分开。

## HD-024 — 手动卸载与重新驻留

2027-01-02 · 已确认，待实施。修订此前关于卸载前固定保存及终态仅随关闭清理的约定。

默认卸载不依赖存储。需要保留恢复点时可显式要求在同一操作内先保存后卸载，避免两次独立调用之间的进度变化。终态仅允许释放。Host 移除整个驻留项，恢复统一使用 Core from_checkpoint，拒绝覆盖现存实例，保留原 ID 并重新绑定资源。

## HD-025 — 恢复进度校验

2027-01-02 · 已确认，待实施。补充 HD-021。

InvocationRecord 和 CheckpointRecord 共享由 Host 管理的 progress_version。最新快照也可能落后于执行进度，时间戳和可选事件均不适合判定。相同进度的多份快照均可恢复，旧进度仅允许查询。校验范围限已保存的进度，不覆盖进程中断或写入失败造成的未知变化。暂不支持 Fork 与回退。
