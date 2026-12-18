# AutoAgent Host — 总体设计

## 1. 定位

Host 是面向单个 Worker / Process 的可嵌入 Python SDK，基于 autoagent-core 管理已注册 Workflow、Invocation 及标准执行数据。Host 不创建 Worker，不承担分布式协调，不依赖 autoagent-agent 或 HTTP Server。Core 保持独立执行内核，不认识 Host 或 Storage。

本文件记录已确认的总体边界。具体 API、数据模型、并发与持久化契约尚待设计确认，不把本文中的功能方向视为实现授权。

## 2. 功能域

| 功能域 | 职责 |
| --- | --- |
| Registry | Workflow 注册、ID/Version 查找、编译结果及图元数据；可执行定义由调用方提供 |
| Invocation | 创建、持有、运行和控制 Invocation；协调执行 Task、稳定边界 Checkpoint、Load/Unload |
| Storage | 标准运行数据的 Memory 与数据库存储、查询；不持有 Core RuntimeState |
| Events | 对接 Core 独立同步 Runtime/User Event Handler，处理 Runtime Event / User Event 的保存和实时观测 |
| Codec | Host 提供默认通用编解码能力；外部公开原生类型及业务对象的序列化与反序列化，具体格式和扩展契约待确认 |
| Query | 提供当前运行信息和历史记录访问，区分实时状态与已保存事实 |
| Lifecycle | Host 自身启停、执行 Task 和所用资源的生命周期协调 |

上述划分是逻辑职责，不要求每个功能域建立独立 Manager、Package 或接口层。具体文件组织随实现确定。

## 3. Storage 与 Events

- Storage 属于 Host Package 内部，保持可独立使用，不另建 Storage Package。
- 默认 MemoryStorage，历史标准记录默认保留，不自动删除；这不等于保留全部终态 Invocation 对象或 Core 中间状态。
- 支持数据库持久化，技术方向为 SQLAlchemy ORM、SQLite 和 PostgreSQL。数据库模式不以完整内存历史为前提；已提交 Event 可以释放其临时内存引用，不依赖 Invocation 进入终态。
- 运行数据与业务产品数据分离。通用范围为 Workflow 元数据、Invocation 记录、Checkpoint、Runtime Event、User Event、执行结果等。Session、Conversation、用户与 App 数据由上层定义。具体字段和接口待确认。
- Checkpoint 用于恢复，Runtime Event 用于观测，User Event 用于业务交互；不使用事件历史重建 Core RuntimeState。两种事件保留各自 Core 契约。Checkpoint 由 Host 在稳定边界主动提取，不经过 Event Handler。
- Core 按 DEC-038 直接提供原生 Checkpoint/RuntimeEvent/UserEvent，生成时完成其私有结构转换；不提供 Codec、EventSink 或 record 转换 API。Host 绑定独立同步 Handler 与 runtime_event_level，按需求分发、消费或存储；不需要对 Core 私有状态注册适配器。
- Host 默认提供通用 Codec，统一承担需要持久化/传输的公开 Core 数据及业务对象的编解码；不要求所有消费路径必须编码。对要求时间点稳定性的记录，Host 在恢复执行或事件同步交付返回前完成编码或必要隔离，再进行延迟写入。延迟消费及业务值类型支持属于 Host/调用方职责，具体 Codec API、格式、注册、MemoryStorage 策略和失败处理待详细设计确认。
- 上述 Core 接口变更已验收，并经 main `eca12dd941381ff78f6e52a8b0f382b7534ce904` 同步至 host（merge `9e3369599d3e9180048e8e0b31f2ce52553cef8f`）。见 [Core External Interface Simplification](../../autoagent-core/docs/requirements/CORE-EXTERNAL-INTERFACE.md)（同仓 Core 文档位于 `packages/autoagent-core/docs/requirements/`）。
- Invocation 驻留、待写入数据驻存、历史数据保留是不同问题。Storage 不自行决定何时卸载 Invocation。

待讨论：Memory 事件所有权与编码、数据库 Event 写入与批次模型、缓冲上限及 Backpressure、持久化失败与 flush、实时订阅与历史查询一致性、Checkpoint/Result/Record 的提交边界、数据库连接/事务及扩展方式。未确定具体表结构、接口、默认配置或自动管理策略。

## 4. 最新 Core 公共接口约束（2026-12-17 同步基线）

以下记录已验收 Core 的实际契约，不代表新增 Host 实现决策。

- Checkpoint 是带独立结构版本的原生 dict，包含复合 Key、tuple、set、公开 Core 类型以及业务对象；仅在无 active drive 的 created/paused/suspended 稳定边界获取。运行中和终态不支持 Checkpoint；终态结果单独处理。load/from_checkpoint 需要匹配的 Workflow ID/Version，恢复时重新绑定 Handler 与 level。Core 当前不提供 Fork、运行中 Checkpoint、State Operation 或 Event Replay 恢复 API。
- Checkpoint/事件只提供语义只读，业务对象及部分容器可能共享引用；不能把冻结的 Event 外壳或浅层 dict 当作历史快照。Codec/隔离必须保留缺失与 None、复合键及需要的类型/引用语义；所需类型与引用语义在 Phase 1 各功能域及 1.6 汇总确定，Codec 与 Storage 具体支持契约在 Phase 2 确认。
- RuntimeEvent 与 UserEvent Handler 为独立同步 Callable；不绑定时不生成相应 Event、不调用相应 Mapper、不推进对应序号。两个序号独立，Checkpoint 保留高水位，恢复不补发历史。RuntimeEvent 有 event_type、payload、timing、has_data/data；UserEvent 仅 invocation_id、sequence、timestamp、type、data。两种 timestamp 为 Unix epoch 微秒；Timing duration 为纳秒。普通 Handler 异常被 Core 隔离并记录，不转为业务失败或 Retry。
- Invocation 构造期间可同步交付 InvocationCreated；Host 接入需考虑 Invocation 尚未登记时的事件。run/resume 可在稳定边界返回而非必然终态；respond 不主动 drive，watch 是当前观察而非历史事件流。Host 应保留 Core 原有控制和 event loop ownership 语义，不能以后台 Task 状态代替 Invocation 状态。
- Core DEC-041 已正式验收并经 main `f66151725903045a57da89a6b7263d09970babcb` 同步至 host，见 [Invocation Result Context 最终验收](../../autoagent-core/docs/reviews/INVOCATION-RESULT-CONTEXT-ACCEPTANCE.md)。InvocationResult 默认提供原生只读 context: Mapping[str, Any]，与 outputs、errors、state 同为可消费的公开产物，无值时为空 Mapping。resident result/watch 读取当前 Live Context，已提交 Patch 可触发 Watch；非终态稳定边界的控制返回值隔离 Context 顶层 Mapping，业务子值仍共享；completed/failed/cancelled 均保留已提交 Context。Unload/Load 与 Checkpoint 格式及 Event 契约不变，不通过终态 Checkpoint 或 Event 重建 Result Context。
- Phase 1.2 的 Result 设计须纳入 Context 的原生消费、实时与稳定边界区分、终态引用生命周期以及后续持久化/查询需求。持有 Invocation/Result 或其 Context 视图会延长业务值寿命；Host 自行决定持有、投影、必要隔离/编码、保存及释放策略，不预设全部 Context 必须持久化、不新增 Session 或自动跨 Invocation 传递。具体 DTO、查询 API、存储格式及策略待相应阶段确认，不授权额外生产实现。
- 待设计（不视为批准）：事件接收失败的可见性与持久化状态、序号空洞及从旧 Checkpoint 恢复时的历史冲突、Memory 历史隔离、原生与编码记录的边界、跨记录内容共享是否有必要。Storage 不以实现通用 Artifact Store 或恢复日志为前提。

## 5. 上层边界

本地 Server 将 Host API 服务化；Workflow UI 提供通用开发调试视图。CLI 可直接使用 Host 或 Storage，也可通过 Server 控制其他进程。Evaluation 可消费标准执行记录。Coding Agent、Agent App 可嵌入 Host 并自行管理业务数据。未来中心化平台在 Worker 内使用 Host，自行负责 Worker 分配、所有权、路由、租约与故障协调；不在 Host 内提前实现这些能力。上述均为上层独立功能，不属于当前 Host 实现范围。

## 6. 功能与数据基础设施的设计依赖

负责人于 2026-12-13 确认（HD-005）：先确定 Host 各功能域的能力、对象关系、数据内容、读写/查询需求、所有权、生命周期及异常语义，再据此设计 Codec、Storage Contract 与数据库表结构。实现顺序仍以数据基础设施为先；不为了编码、数据库或实现便利性改变已确认的合法功能语义。

Workflow Registry、Invocation/Task/Result、Events、Checkpoint/Recovery/Residency、Host Lifecycle 的详细契约在 Phase 1 逐步补充到本文件；统一数据模型与内容重复需求在 1.6 汇总。具体 Codec 格式、类型注册、Storage API、ORM schema、索引及实现策略在 Phase 2 按确认需求设计；不提前选定 Artifact Store 或通用引用系统。Phase 1 为设计阶段，不编写生产代码。

每个重要结论经负责人确认后及时更新本文件及必要的 DECISIONS，不必等待整个 Phase 完成；未决问题明确标记。实现前形成相应 requirements，阶段范围与进度以 [ROADMAP](ROADMAP.md) 为准。

## 7. Workflow Registry

Phase 1.1 功能设计于 2026-12-16 收口，独立部分先行实施安排见 ROADMAP Phase 1.1，完整 Storage 集成见 Phase 4.1。依据 Core main `d5b35d86` 的 Workflow、Compiler、IR、Expansion、Invocation 实现，及 V2 AutoAgent/refactor `63a22a0` 的 Definition Snapshot、WorkflowGraph、DefinitionDetails、RunWorkflowForm、jsonSchema。以下为功能契约，不预设最终 Python API、DTO、ORM 表或编码格式。

### 7.1 身份与版本

- 直接采用 Core 的 (workflow_id, version) 作为可执行定义与历史 Metadata 的逻辑身份。version 是开发者提供的非空字符串，沿用 Core 默认值；同一 ID 的不同 Version 可同时注册及执行。Host 不推断 latest、不自动生成版本、不强制 SemVer。
- 当前范围不引入独立 Revision、Definition Hash 身份或源码指纹。V2 的自动 Revision 只能表达描述变化，不能证明 Python Callable、闭包或外部资源实现一致；不将其作为恢复兼容性保证。开发者负责在不兼容变更时使用新 Version。
- 当前 Registry 中相同 ID + Version 重复注册直接报错，不隐式覆盖，也不提供 replace 或 unregister。Storage 中已有历史版本不等同于当前 Registry 重复注册，Host 重启后可以重新注册对应定义。
- 历史 Metadata 不因重新注册而被覆盖；同版本明确存在定义结构冲突时应报错并要求使用新 Version。具体比较字段、Metadata 格式演进与一致性检查策略在 Phase 1.6 / 2 确认，不引入代码等价证明，也不以无法提取 Schema 为非法定义。
- Invocation 历史与 Checkpoint 应关联对应 Workflow ID + Version；恢复依赖匹配的可执行 IR，不从 Metadata 重建代码。恢复准入与旧 Checkpoint 历史关联在 Phase 1.4 继续细化。

### 7.2 注册及生命周期

- 调用方提供已经构建的 Workflow 或已经编译的 WorkflowIR。传入 Workflow 时由 Core WorkflowCompiler 编译一次，传入 IR 时直接复用，不重复实现 Compiler 或执行图。
- Registry 保存可执行 IR，供多个 Invocation 共享。注册时提取并保存对应 Metadata；注册成功后才可被查询和用于新执行，编译/必要存储失败不得留下半注册的可执行条目。具体同步/异步 API、并发准入与提交机制在 Lifecycle / Storage 设计中确定。
- 支持启动配置中的注册及 Host 运行期间新增注册；例如 Agent 生成代码、外部加载为 Workflow 后调用注册。两条路径遵守同一注册语义。Host 不负责读取 Python 文件、执行源码、代码部署、更新项目 manifest 或自动扫描。
- Registry 生命周期随 Host；关闭后释放可执行注册项，不因此删除历史记录。SubWorkflow 是静态展开的 placement，不自动作为独立可执行 Workflow 注册。
- 可执行定义仅驻留内存，不把 Workflow/IR 中的 Callable、Reducer 等代码对象持久化。历史 Metadata 可独立保存、查询，即使当前 Host 未注册对应版本。

### 7.3 Workflow Metadata

一份逻辑 Metadata 支持 Summary、轻量 Graph、按需 Workflow/Node/Edge/Group Definition 及 Entry Input Schema 查询。查询视图不代表多份独立存储。Metadata 描述编译执行图，不保存实际执行 Input/Output、错误、耗时、计数、状态等动态事实；是否 runnable 从当前 Registry 动态判断。

| 范围 | 功能数据 |
| --- | --- |
| Workflow | workflow_id、version、failure_policy、entry_node_ids、exit_node_ids、nodes、edges、loop_regions、groups |
| Node | 实际编译 node_id、Operator ID、entry handler 的可读名称、is_async、stream_kind；OperatorContract input/output/chunk 类型描述及可得 Schema；unit_output_type 与 output_type（不同阶段语义才需要额外描述） |
| Continuation | 名称、HandlerIR.inputs 类型描述、is_async、stream_kind |
| Hooks | InputMapping、OutputBinding、Map aggregate、Stream reducer、UserEvent mapper 的配置存在性及可读名称；UserEvents 保留配置的触发阶段 |
| Policies | Map max_concurrency、Retry max_attempts/backoff_seconds/retry_on 类型名称、Timeout seconds |
| Edge | id、source、target、condition 描述/存在性、is_control_edge（来自 IR.control_edges） |
| Loop | id、header_node_id、node_ids、entry_edge_ids、back_edge_id、exit_edge_ids、parent_loop_region_id |
| Group | placement 的唯一 ID、parent_group_id、label（placement.id）、child workflow_id/version、直接归属的最终编译 node_ids |

类型信息服务于 Inspector、输入示例及外部 UI；相同语义不重复定义 Schema，保留 Operator、Unit 和 Node 最终输出之间的真实差异（例如 Stream reducer / Map aggregation）。保存可读描述而非 Callable、源代码、私有索引或固定 Hook 协议的重复 Schema。允许缺少无法提取的描述，不以 Metadata 生成能力限制 Core 合法类型。完整原始 Workflow 图不是必需内容。

不继承 V2 的 Capability/SystemCommand、Signal、Resource、Recovery Mode、Session、Hook Version、旧 Edge on=complete/error 或源码部署数据。Workflow/Node/Edge 的详细配置可以按需查询，不必随 Graph 一次返回全部数据。具体 DTO、格式版本、注册时间、扩展描述字段、查询分页、字段去重与物理存储留给 Phase 1.6 / 2。

### 7.4 SubWorkflow Group

保留 V2 UI 的嵌套分组、折叠/展开、Group Inspector 与节点定位能力。分组只描述编译图，不代表独立 Invocation。真实 placement 路径、父子关系及直接节点成员必须由 Core 编译期间提供；同一个 child Workflow 多次 placement 需区分，成员以裁剪后的最终执行图为准，保留仍有后代节点但无直接节点的 Group。不通过 slash 前缀猜测，也不在 Host 重新运行展开算法。

Core Group Metadata 已于 2026-12-16 正式验收（DEC-040，[验收报告](../../autoagent-core/docs/reviews/SUBWORKFLOW-GROUP-METADATA-ACCEPTANCE.md)），通过 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283` 同步至 host。Host 可直接读取公开 WorkflowIR.groups（无 SubWorkflow 时为空 tuple），按既定 Metadata 契约投影六个字段；Group ID 作为所属 IR 内不透明的稳定身份，父子关系以 parent_group_id、直接归属以 node_ids 为准。子 Workflow ID/Version 仅描述，不作为注册或恢复身份。Core 依赖已满足；不得因 Group 改变调度、Checkpoint、执行身份或现有合法图。

### 7.5 Entry Input 描述

入口级 Schema 以 Invocation Input 而非任意 Operator Input 为目标。支持 V2 的输入示例、JSON 编辑提示、字段说明与未来表单；Host 提供描述，不实现 UI。

| 入口 | 描述 |
| --- | --- |
| 零参数 Operator | 不接受 Input，区别于显式 null |
| 普通单参数、无 InputMapping | 使用 OperatorContract.input |
| Map、无 InputMapping | list[单元输入类型]，包括未知元素类型时的数组形状 |
| 存在 InputMapping | 真实 Invocation Input 不可由 Operator 合同推断，默认提供无约束输入描述 |
| 显式 None 类型的单参数 | 支持 null |
| Any / 不可解析类型 | 尽可能保留可读类型及已知结构，不强行生成 Schema |

优先使用标准 JSON Schema；Phase 1.1 使用 Host 中的 Pydantic TypeAdapter 直接生成整体类型 Schema，不在 Core 引入依赖。Map 入口优先生成整体 list 类型 Schema，失败则保留 array 形状。未知类型可简化为安全名称、已知外层形状或 Unknown；不要求自行递归解析类型、拼接子 Schema 或修复引用。生成 Schema 或可读描述失败时回退，不阻止合法注册。Schema 用于描述而非给原生 Python 调用新增强制验证。显式 Entry Schema 扩展、JSON 到 Python 对象的转换/验证在 Phase 1.2 外部输入边界与 Phase 1.6 数据契约继续讨论，不视为本阶段实现授权。

### 7.6 查询功能

提供注册、按 ID + Version 获取可执行 IR、列出当前注册项、读取及列出历史 Metadata、轻量 Graph、按需 Definition 与入口描述。历史可由 Storage 独立查询，不需要加载 IR 或初始化 Invocation；当前可执行性由 Host 提供。具体 API 命名及查询契约在统一数据模型和实现阶段确定。

2026-12-17 负责人允许先行开发 Registry 中不依赖 Storage 的部分，见 [PHASE1.1](requirements/PHASE1.1.md)。历史持久化、跨重启一致性与完整生命周期留待后续阶段，不新增临时 Storage 抽象。Phase 4.1 实现前形成剩余增量 requirements。

2026-12-17 负责人要求直接重写未验收的 Phase 1.1（HD-009）。Registry 使用简单进程内注册映射，Metadata 优先为普通 JSON 兼容描述数据，语义只读，不建设通用不可变包装、序列化或类型处理框架。查询由一份逻辑 Metadata 派生，不为每个视图或嵌套字段创建专门公开 DTO。旧实现 API/DTO 不构成兼容要求；功能契约不变，具体简化及验收范围以更新后的 PHASE1.1 为准。

2026-12-18 Phase 1.1 独立实现通过复验并获负责人正式验收，见 [Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)。本期实际提供进程内 WorkflowRegistry、共享编译 IR、单份静态 Metadata 及其 Summary、Graph、Definition、Entry Input 查询；完整 Host 与 Storage 集成按 Phase 4.1 进行。
