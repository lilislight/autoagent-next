# AutoAgent Host — 总体设计

## 1. 定位

Host 是面向单个 Worker / Process 的可嵌入 Python SDK，核心定位为**单进程 / 单 Worker 的执行托管容器 + 标准执行数据层**。它基于 `autoagent-core` 收口上层应用普遍需要的五类通用运行设施：多 Workflow / 多版本定义托管、多 Invocation 并发运行与控制、`bindings` 注入及稳定边界恢复卸载、双通道事件实时观测与异步落盘、以及 5 类标准执行数据的内存 / 数据库持久化查询。

三包保持严格单向依赖、互不循环：

- `autoagent-core`：零依赖纯执行内核，不认识 Host、Storage 或 Agent；
- `autoagent-agent`：仅依赖 `core`（不依赖 `host`），提供模型、工具、上下文及可复用的 `agent_workflow`；
- `autoagent-host`：仅依赖 `core`（不依赖 `agent`、HTTP Server 或 UI），不创建 Worker，不承担分布式调度、Session/Conversation 或用户权限。

上层应用（CLI、Coding Agent、本地 Web Server、未来分布式平台 Worker）按需同时组合 `host` 与 `agent`。本文件记录已确认的总体边界与功能契约；具体 API、数据模型、并发与持久化细节按阶段确认，不将未决方向视为实现授权。

## 2. 核心组件划分

Host 在逻辑上收敛为四块高内聚组件：

| 组件 | 核心职责 | 说明 |
| --- | --- | --- |
| Registry & Metadata | Workflow 注册、`(workflow_id, version)` 查找、编译共享 `WorkflowIR`、静态图/节点/入口 Schema 提取与历史留存 | 进程内基线已在 Phase 1 验收；历史持久化与跨重启冲突检查在 Phase 3/4 补齐 |
| Runtime / Execution Manager | 进程内活跃 Invocation 驻留表、前后台 Drive `Task` 管理、控制原语透传、`bindings` 注入、`checkpoint / unload / load` 切换 | 不复制 Core 状态机；驱动与控制语义信任 Core Control Matrix |
| Event Pipeline | 对接 Core 独立同步 Runtime/User Event Handler；进程内实时订阅；数据库模式下的同步编码隔离、异步缓冲、批量写入、Backpressure 与关闭 flush | 兼顾低延迟实时推流与非阻塞审计落盘，支持历史回放与实时订阅无缝衔接 |
| Codec & Storage | 默认通用 `Codec` 与可独立使用的 `Storage`（`MemoryStorage` + 基于 SQLAlchemy 的 `DatabaseStorage`） | 负责 5 类标准事实的持久化与查询：Workflow Metadata、Invocation & Result/Context、Checkpoint、RuntimeEvent、UserEvent |

Host 是应用操作的统一入口。Registry、Storage、Codec 和事件管线由内部协作。查询按使用目的组织，Host 负责合并可展示的当前与历史数据，执行与控制仅使用当前可执行定义和驻留实例。调用方无须自行合并两套查询。分步实施见 [Phase 4.1.1](requirements/PHASE4.1.1.md) 和路线图。

## 3. Storage 与 Events

- Storage 属于 Host Package 内部，保持可独立使用，不另建 Storage Package。
- 默认 `storage=None`，仅驻留运行，不写历史、不自动调用 Codec。显式配置 `MemoryStorage` 可在该存储实例内保留历史，数据库后端在 Phase 4.2 提供。Codec 独立可配置，也可由展示层自行使用。终态 Invocation 暂留内存。
- 支持数据库持久化，技术方向为 SQLAlchemy ORM、SQLite 和 PostgreSQL。数据库模式不以完整内存历史为前提；已提交 Event 可以释放其临时内存引用，不依赖 Invocation 进入终态。
- 运行数据与业务产品数据分离。通用范围为 Workflow 元数据、Invocation 记录、Checkpoint、Runtime Event、User Event、执行结果等。Session、Conversation、用户与 App 数据由上层定义。
- Checkpoint 用于恢复，Runtime Event 用于观测，User Event 用于业务交互；不使用事件历史重建 Core RuntimeState。两种事件保留各自 Core 契约。Checkpoint 由 Host 在稳定边界主动提取，不经过 Event Handler。
- Core 按 DEC-038 直接提供原生 Checkpoint/RuntimeEvent/UserEvent，生成时完成其私有结构转换；不提供 Codec、EventSink 或 record 转换 API。Host 绑定独立同步 Handler 与 runtime_event_level，按需求分发、消费或存储；不需要对 Core 私有状态注册适配器。
- Host 默认提供通用 Codec，统一承担需要持久化/传输的公开 Core 数据及业务对象的编解码；不要求所有消费路径必须编码。对要求时间点稳定性的记录，Host 在恢复执行或事件同步交付返回前完成编码或必要隔离，再进行延迟写入。
- 上述 Core 接口变更已验收，并经 main `eca12dd941381ff78f6e52a8b0f382b7534ce904` 同步至 host（merge `9e3369599d3e9180048e8e0b31f2ce52553cef8f`）。见 [Core External Interface Simplification](../../autoagent-core/docs/requirements/CORE-EXTERNAL-INTERFACE.md)（同仓 Core 文档位于 `packages/autoagent-core/docs/requirements/`）。
- Invocation 驻留、待写入数据驻存、历史数据保留是不同问题。Storage 不自行决定何时卸载 Invocation。

### 3.1 历史记录与保存选项（HD-014、HD-015）

- MemoryStorage 与 DatabaseStorage 提供相同的数据隔离语义。已保存的内容独立于执行对象和读取方的后续修改。记录可通过明确写入更新。两种实现可采用不同的内部表示。
- 保留五类逻辑记录。每个 Workflow 版本共享一份 Metadata。每个 Invocation 一条 InvocationRecord，合并基本信息与结果，仅保留最新状态及对应结果；列表使用轻量投影。Checkpoint、RuntimeEvent、UserEvent 各自独立。物理分表留到数据库阶段。
- 启用 Storage 后必存 Workflow Metadata、Invocation 基本信息和 Errors。在创建 Invocation 时通过 `storage_options` 指定 `StorageOptions`，不提供 Host 级覆盖。Input、Outputs、Result Context 和两类 Event 分别可选，仅 Context 默认关闭，其余四项默认开启。
- `runtime_event_level` 独立控制 Core 事件详细程度。保存开关只影响对应历史内容。UserEvent 还须满足 DEC-043 的 `event.persist`。禁存临时事件不影响其正常交付、编号或其他记录。
- 历史记录在 created、paused、suspended、completed、failed、cancelled 稳定边界更新，包含公开挂起信息。实时状态以 Core 为准。挂起和暂停不自动创建快照。每份已保存的 Checkpoint 有独立 ID，允许多份共存。关闭历史 Context 不裁剪快照。
- 后续集成时，注册或创建的必要写入失败应报告操作失败。执行结果和事件保存失败独立报告，不改变业务执行结论。手动保存失败报错。卸载默认只释放，显式选择保存时须先保存成功，见 §8.8。

### 3.2 Codec 与独立存储契约（HD-015）

- Record 是统一存储模型，与 ORM 和驻留对象分离。单一同步 Codec 提供 `encode(value, *, strict=False)`、`decode(value, as_type=None)`、`json_view(value)`。历史读取保留编码数据，展示无需加载业务类，按需显式解码。可信类型可自动恢复，也可指定目标类型。支持常见原生类型、Pydantic、dataclass 及自定义 to_dict/from_dict，无须逐类注册。 自动恢复仅用于可信数据，默认限于内置支持类型和已加载且获准恢复的应用类型。允许显式配置可信模块范围。不得仅凭模块已加载或载荷声明的路径授权恢复。指定目标类型时直接使用该类型。展示只展开数据引用，限制过度展开，不触发业务代码。
- 普通历史对不支持的局部值降级。严格编码保留快照的复合键、所需类型和共享引用，无法可靠恢复则明确失败。首版无需支持循环引用。独立编码之间不共享可变快照。严格保存和快照恢复不得运行 Pydantic 私有属性的默认工厂。仅支持未赋值的无默认私有属性和未变更的简单静态标量默认值，无法保真的私有状态显式拒绝。普通展示不导出私有字段。 编码时即可确定无法定位且无可靠恢复方式的类型须在严格编码阶段失败。Pydantic 导出和重建均需验证共享关系。
- HD-017 区分普通输入构造与快照恢复。普通 JSON 指定目标类型时走正常业务校验与初始化。带类型的模型快照按已保存的内部字段和实际状态恢复，即使显式指定相同类型也不重复应用别名或初始化逻辑。必要校验不得改写已保存的值、类型、精度或字段设置状态。历史挂起请求与错误详情走普通编码。未保存、原值缺失、显式空值和实际值分别表达，部分更新省略字段保持原值。
- Storage 提供 14 个异步业务方法，读写隔离，Invocation 部分更新。单次写入包括整批同类事件原子提交。普通摘要列表用 cursor，两类事件分别按各自 sequence 查询。首版不提供删除、跨方法事务或混合事件查询。
- HD-016 确认跨记录按 ID 逻辑关联，允许独立写入。历史 Workflow 同版本结构相同则幂等，冲突不覆盖。Invocation、Checkpoint 新增及各事件通道内的重复键均报冲突，更新目标缺失单独报错。同类事件可跨 Invocation 成批追加。普通列表采用固定排序，Invocation 更新不改变游标位置，具体规则见 [Phase 3 §2](requirements/PHASE3.md)。
- [Phase 3 需求与验收](requirements/PHASE3.md) 限于独立数据层与真实数据验证。Host 自动持久化、卸载加载及并发控制在 Phase 4.1 接入。实时订阅、异步批量写入、背压、flush 与历史衔接留到 Phase 5。

## 4. 最新 Core 公共接口约束（2026-12-27 同步基线）

以下记录已验收 Core 的实际契约，不代表新增 Host 实现决策。

- Checkpoint 是带独立结构版本的原生 dict，包含复合 Key、tuple、set、公开 Core 类型以及业务对象；仅在无 active drive 的 created/paused/suspended 稳定边界获取。运行中和终态不支持 Checkpoint；终态结果单独处理。load/from_checkpoint 需要匹配的 Workflow ID/Version，恢复时重新绑定 Handler、level 与 bindings。Core 当前不提供 Fork、运行中 Checkpoint、State Operation 或 Event Replay 恢复 API。
- Checkpoint/事件只提供语义只读，业务对象及部分容器可能共享引用；不能把冻结的 Event 外壳或浅层 dict 当作历史快照。Codec/隔离必须保留缺失与 None、复合键及需要的类型/引用语义。
- RuntimeEvent 与 UserEvent Handler 为独立同步 Callable；不绑定时不生成相应 Event、不调用相应 Mapper、不推进对应序号。两个序号独立，Checkpoint 保留高水位，恢复不补发历史。RuntimeEvent 有 event_type、payload、timing、has_data/data；UserEvent 含 invocation_id、sequence、timestamp、type、data、persist（DEC-043）。两种 timestamp 为 Unix epoch 微秒；Timing duration 为纳秒。普通 Handler 异常被 Core 隔离并记录，不转为业务失败或 Retry。
- Invocation 构造期间可同步交付 InvocationCreated；Host 接入需考虑 Invocation 尚未登记时的初始化顺序与失败回滚。run/resume 可在稳定边界返回而非必然终态；respond 不主动 drive，watch 是当前观察而非历史事件流。Host 应保留 Core 原有控制和 event loop ownership 语义，不能以后台 Task 状态代替 Invocation 状态。
- Core DEC-041 已正式验收并经 main `f66151725903045a57da89a6b7263d09970babcb` 同步至 host，见 [Invocation Result Context 最终验收](../../autoagent-core/docs/reviews/INVOCATION-RESULT-CONTEXT-ACCEPTANCE.md)。InvocationResult 默认提供原生只读 `context: Mapping[str, Any]`，与 outputs、errors、state 同为可消费的公开产物，无值时为空 Mapping。resident result/watch 读取当前 Live Context，已提交 Patch 可触发 Watch；非终态稳定边界的控制返回值隔离 Context 顶层 Mapping，业务子值仍共享；completed/failed/cancelled 均保留已提交 Context。Unload/Load 与 Checkpoint 格式及 Event 契约不变，不通过终态 Checkpoint 或 Event 重建 Result Context。
- Core DEC-042（Invocation Runtime Bindings）已正式验收（Core 正式源码验收提交 `0cdc526`）并同步至 host，见 [Invocation Runtime Bindings](../../autoagent-core/docs/requirements/RUNTIME-BINDINGS.md)。`Invocation.__init__`、`load`、`from_checkpoint` 均接受可选 `bindings: Mapping[str, Any] | None = None`（校验顶层 `str` 键并浅隔离顶层容器，值原样借用）；Operator 内通过 `RuntimeAPI.current().bindings` 读取只读视图；独立嵌套 Invocation 与外层 `RuntimeAPI` 及 `bindings` 严格隔离；Core 绝不自动将 `bindings` 纳入 `Context`、`InvocationResult`、`watch()`、`RuntimeEvent`、`UserEvent` 或 `checkpoint()`，并在 `unload()` 与终态立即释放引用（不负责调用外部绑定对象的清理方法）。Host Phase 2 需明确 `bindings` 在创建与驱动中的透传边界，Phase 3/4 恢复时由调用方显式重绑定。
- Phase 2 / Phase 3 的 Result 与数据模型设计须纳入 `context` 的原生消费、实时与稳定边界区分、终态引用生命周期以及持久化/查询策略。持有 Invocation/Result 或其 Context 视图会延长业务值寿命；Host 自行决定持有、投影、必要隔离/编码、保存及释放策略，不预设全部 Context 必须持久化、不新增 Session 或自动跨 Invocation 传递。
- 待设计（不视为批准）：事件接收失败的可见性与持久化状态、跨记录内容共享是否有必要。Storage 不以实现通用 Artifact Store 或恢复日志为前提。

## 5. 上层边界

本地 Server 将 Host API 服务化；Workflow UI 提供通用开发调试视图。CLI 可直接使用 Host，也可通过 Server 控制其他进程。Evaluation 可消费标准执行记录。Coding Agent、Agent App 可同时组合 `autoagent-host` 与 `autoagent-agent`：由 `agent` 提供 `agent_workflow`、工具与状态模型，由上层应用管理 Session ↔ Invocation 映射、将运行期依赖（如 `AgentDeps`）通过 `bindings` 注入并交由 `host` 托管执行、流式订阅与挂起恢复。未来中心化平台在 Worker 内使用 Host，自行负责 Worker 分配、所有权、路由、租约与故障协调；不在 Host 内提前实现这些能力。上述均为上层独立功能，不属于当前 Host 实现范围。

## 6. 纵向递进设计与实现策略（HD-010）

负责人于 2026-12-27 确认调整开发策略（HD-010，替代 HD-005）：放弃先写完 6 域纸面设计再自底向上建库的瀑布节奏，改为**“先跑通进程内运行时闭环，再用真实运行数据沉淀统一数据模型与存储，最后补齐高频异步事件管线”**的 6 阶段纵向递进路线（见 [ROADMAP](ROADMAP.md)）。

核心原则保持不变：

- **不为了编码、数据库或实现便利性改变已确认的合法功能语义**；
- **同步 / 异步边界前置对齐**：在 Phase 2 敲定 `Host` 公开 API 前，预先明确纯内存同步操作与未来可能触发异步 Storage I/O 的 `async` 操作边界，使 Phase 3（MemoryStorage）、Phase 4（DatabaseStorage）与 Phase 5（异步 Event 管线）平滑增量接入；
- **渐进设计、先契约后实现**：每个阶段开始编码前先确认该阶段设计决策并更新本文件及 `DECISIONS.md`，随后形成阶段 `requirements` 再实施，不将讨论中的提案或路线图视为实现授权；
- **历史映射**：Phase 1 已验收进程内 Registry。Phase 3 提供 Metadata 独立存取，Phase 4 规划数据库历史与跨重启检查。Registry 自动写入在 Phase 4.1 接入。

## 7. Workflow Registry

Phase 1.1 功能设计于 2026-12-16 收口，独立部分先行实施安排见 ROADMAP Phase 1.1，历史存取范围见 §3。依据 Core main `d5b35d86` 的 Workflow、Compiler、IR、Expansion、Invocation 实现，及 V2 AutoAgent/refactor `63a22a0` 的 Definition Snapshot、WorkflowGraph、DefinitionDetails、RunWorkflowForm、jsonSchema。以下为功能契约，不预设最终 Python API、DTO、ORM 表或编码格式。

### 7.1 身份与版本

- 直接采用 Core 的 (workflow_id, version) 作为可执行定义与历史 Metadata 的逻辑身份。version 是开发者提供的非空字符串，沿用 Core 默认值；同一 ID 的不同 Version 可同时注册及执行。Host 不推断 latest、不自动生成版本、不强制 SemVer。
- 当前范围不引入独立 Revision、Definition Hash 身份或源码指纹。V2 的自动 Revision 只能表达描述变化，不能证明 Python Callable、闭包或外部资源实现一致；不将其作为恢复兼容性保证。开发者负责在不兼容变更时使用新 Version。
- 当前 Registry 中相同 ID + Version 重复注册直接报错，不隐式覆盖，也不提供 replace 或 unregister。Storage 中已有历史版本不等同于当前 Registry 重复注册，Host 重启后可以重新注册对应定义。
- 历史 Metadata 不因重新注册而被覆盖；同版本明确存在定义结构冲突时应报错并要求使用新 Version。按静态定义结构比较，忽略写入时间等存储属性，不引入代码等价证明，也不以无法提取 Schema 为非法定义。
- Invocation 历史与 Checkpoint 应关联对应 Workflow ID + Version；恢复依赖匹配的可执行 IR，不从 Metadata 重建代码。恢复准入及过期判断见 §8.8。

### 7.2 注册及生命周期

- 调用方提供已经构建的 Workflow 或已经编译的 WorkflowIR。传入 Workflow 时由 Core WorkflowCompiler 编译一次，传入 IR 时直接复用，不重复实现 Compiler 或执行图。
- Registry 保存可执行 IR，供多个 Invocation 共享。注册时提取并保存对应 Metadata；注册成功后才可被查询和用于新执行，编译/必要存储失败不得留下半注册的可执行条目。具体同步/异步 API、并发准入与提交机制在 Lifecycle / Storage 设计中确定。
- 支持启动配置中的注册及 Host 运行期间新增注册；例如 Agent 生成代码、外部加载为 Workflow 后调用注册。两条路径遵守同一注册语义。Host 不负责读取 Python 文件、执行源码、代码部署、更新项目 manifest 或自动扫描。
- Registry 仅由 Host 内部持有。注册完成后保留共享 IR 和静态 Metadata，释放初始配置中对原始 Workflow 的额外引用。关闭不删除历史。SubWorkflow 是静态展开的 placement，不自动作为独立可执行 Workflow 注册。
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

不继承 V2 的 Capability/SystemCommand、Signal、Resource、Recovery Mode、Session、Hook Version、旧 Edge on=complete/error 或源码部署数据。Workflow/Node/Edge 的详细配置可以按需查询，不必随 Graph 一次返回全部数据。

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

应用通过三个异步方法管理 Workflow。注册时由外部提供定义，修改后以新版本重新注册。Host 不返回原始 Workflow 或 IR。

- `register(workflow)` 成功返回 `None`。启用存储时复用静态 Metadata，直接调用 `save_workflow` 做原子冲突判断，成功后才发布。启动批次统一发布，已成功的单条历史写入可保留。
- `list_workflows` 合并当前与历史摘要，按 ID 和版本去重，`runnable` 仅表示本 Host 已注册。筛选后按键升序分页。
- `get_workflow_metadata` 返回独立的静态描述，优先当前定义，缺失时读取历史。省略版本时合并范围须唯一。创建 Invocation 仅看当前注册版本，历史不能提供可执行代码。

2026-12-17 负责人允许先行开发 Registry 中不依赖 Storage 的部分，见 [PHASE1.1](requirements/PHASE1.1.md)。历史持久化、跨重启一致性与完整生命周期留待后续阶段，不新增临时 Storage 抽象。

2026-12-17 负责人要求直接重写未验收的 Phase 1.1（HD-009）。Registry 使用简单进程内注册映射，Metadata 优先为普通 JSON 兼容描述数据，语义只读，不建设通用不可变包装、序列化或类型处理框架。查询由一份逻辑 Metadata 派生，不为每个视图或嵌套字段创建专门公开 DTO。旧实现 API/DTO 不构成兼容要求；功能契约不变，具体简化及验收范围以更新后的 PHASE1.1 为准。

2026-12-18 Phase 1.1 独立实现通过复验并获负责人正式验收，见 [Phase 1.1 正式验收](reviews/PHASE1.1-ACCEPTANCE.md)。本期实际提供进程内 WorkflowRegistry、共享编译 IR、单份静态 Metadata 及其 Summary、Graph、Definition、Entry Input 查询；历史 Metadata 接入按当前路线图 Phase 3 / 4 推进。

## 8. Host 运行时托管（Phase 2 基线及 Phase 4.1.1–4.1.3 修订）

本节记录 2026-12-28 负责人确认的 Phase 2 进程内 Host 运行时托管契约（依据 HD-010 / HD-011，实施细则见 [PHASE2](requirements/PHASE2.md)）。本阶段聚焦基于 Core 的纯内存多任务托管，不包含事件推流/落盘、Codec、Storage 与 Checkpoint/Unload/Load。 Workflow 公开边界按 HD-018 至 HD-020 修订，实施状态见 ROADMAP。

### 8.1 全异步边界与演进前提

- 后续 Phase 3/4 的 `Storage` 协议统一全 `async`，不维护同步与异步双套存储契约。
- `Host` 对外凡涉及生命周期协调、工作流注册、任务创建与控制、以及未来会触及 Storage I/O 的读写与查询接口一律采用 `async def`（含 `register` 与 `respond`）。
- 仅 `Host(...)` 构造、纯内存只读属性（如状态属性）与 `watch(...)`（与 Core `Invocation.watch()` 对齐，直接返回 `AsyncIterator`）保持同步形态。
- Phase 1 已验收的独立 `WorkflowRegistry` 维持纯同步进程内能力不变；`Host` 组合持有它作为进程内编译与静态描述底座。

### 8.2 Host 生命周期与优雅关闭

- `async with host:` 管理启停。启动时按顺序验证并一次发布初始注册批次，失败不进入运行态且不发布该批次。成功启动后绑定当前 Event Loop，禁止重复启动及关闭后重启。
- Host 自行检查生命周期和 Loop 归属，覆盖注册、查询、控制、观察及关闭。Core 继续负责 Invocation 控制准入。Host 进入关闭流程即拒绝新业务操作，并发关闭者等待同一次清理。
- 结束存量观察。关闭时阻止尚未开始的后台提交在关闭后启动。对于已运行的前台或后台驱动，沿用 Core cancel 并等待收尾，已在取消的只等待。不得取消调用方的业务 Task。无驱动的 created、paused、suspended 不强制取消。清理后释放 Host 持有的运行引用。

### 8.3 Workflow 注册与静态查询集成

- 支持在构造 Host 时传入初始工作流列表（于 `start()` 自动注册），也支持运行期间调用异步注册接口动态新增 `Workflow` 或已编译 `WorkflowIR`。
- 注册规则完全沿用 §7 与 Phase 1 验收契约：以 `(workflow_id, version)` 为唯一键，多版本共存，同键重复注册报错，编译失败不留半注册条目，不提供覆盖替换或注销。
- 静态查询统一经 §7.6 的异步接口，遵守 Host 生命周期与事件循环检查。移除公开 Registry 属性、构造注入和包顶层导出。

### 8.4 Invocation 创建、驻留与 Runtime Bindings

- 创建任务时依据 `workflow_id`（及可选 `version`）从当前注册表获取共享的不可变 `WorkflowIR`：
  - 当该 `workflow_id` 仅注册了 1 个版本时，允许省略 `version` 自动解析；
  - 当该 `workflow_id` 注册了多个版本时，省略 `version` 必须报错，要求显式指定版本号。
- 支持自动生成或由调用方显式指定 `invocation_id`；若 `invocation_id` 在当前 Host 中已存在，直接报错拒绝。
- 业务输入（`input`）、初始上下文（`context`）与指定入口（`entry`）按 Core 原生契约透传，不在 Host 内新增外部 JSON 转换或强制 Schema 校验。
- 运行期依赖（Core DEC-042 `bindings`）：Host 支持配置全局默认 `bindings`，单次创建任务时支持传入局部 `bindings`；两者按顶层键浅合并（同名键以单次调用为准），业务值原样借用、不拷贝。Host 不自行调用外部绑定对象的清理方法，终态释放交由 Core 自动完成。
- 构造 Core `Invocation` 失败时（如非法入口、重复 ID 或非法 `bindings` 键），必须保证原子回滚，不留脏驻留条目。

### 8.5 前后台驱动、等待与控制透传

- **后台提交**：`await host.submit(id)` 返回 None。Host 只在没有未完成的后台 Task 时调度 `invocation.run()`。重复提交复用未完成的 Task，完成后重新提交。Host 不预判 Core 状态，不等待执行开始，不提供后台回复参数。
- **等待**：`await host.wait(id)` 绑定取到的后台 Task，等待到本次边界。取消等待不取消任务。无未完成 Task 时重抛最近一次后台异常或读取当前 Core 结果。成功创建下一次后台 Task 时替换上次异常。已在等待旧任务的调用方仍收到旧结果。
- **前台与审批**：run、resume、pause、cancel、respond 直接委托 Core，保留其取消和并发语义。前台调用不占后台槽位，wait 不等待纯前台调用。运行中可以提交合法回复。需要原子恢复时使用 resume。
- **错误边界**：Host 自身检查和创建 Task 失败在 submit 处抛出。Core 在后台执行时抛出的异常由 wait 传播，包括非法状态。Host 不通过观察状态、事件或回复推断受理。详见 [Phase 2 §5](requirements/PHASE2.md) 和 HD-013。

### 8.6 查询、结果观察与终态驻留

- **摘要**：保留 InvocationInfo 字段。status 表示 Core 状态，has_active_drive 表示存在未完成的后台提交，两者独立。列表仅返回轻量摘要。
- **结果**：get_result 与空闲时正常返回的 wait 读取 Core 当前结果，非终态为 Live View。等待驱动返回的是该次边界结果，保留 DEC-041 原生引用语义。
- **观察**：watch 沿用 Core 的最新状态观察与终态交付语义。单个订阅取消不影响执行或其他订阅。Host 关闭时结束存量订阅并唤醒阻塞取值，无需改变 Invocation 状态或等待消费者退出。
- **终态驻留策略**：进入终态的任务在 Core 自动释放其 `RuntimeState` 与 `bindings` 后，仍保留在 Host 内存驻留表中供摘要与结果查询，直至显式 unload 或 Host 关闭。

### 8.7 Invocation 持久化与查询（HD-021、HD-022）

详见 [Phase 4.1.2](requirements/PHASE4.1.2.md)。以本节修订 Phase 2 的列表、详情和存储边界。

- create_invocation 接受可选 storage_options。无 Storage 时忽略保存配置且不调用 Codec。有存储时创建记录成功后才发布驻留项。Input 只在创建时保存。
- Host 同步编码稳定边界，按 ID 有序调用 Storage，方法成功返回即视为保存成功。物理写入策略由后端负责。同一边界的驱动和控制等待方共享一次保存。稳定态 respond 仅更新挂起信息与时间。业务已生效后的存储失败独立记录，驻留详情显示最近错误。
- list_invocations 返回轻量 Page，按 ID 去重，驻留优先，再筛选和分页。get_invocation 默认只读基本详情。include_data=True 时 data 仅展示已保存的历史字段及其状态、时间，无记录则为空。实时业务数据继续通过驻留 get_result 和 watch 获取。

### 8.8 Checkpoint 与驻留管理（HD-023 至 HD-025）

详见 [Phase 4.1.3](requirements/PHASE4.1.3.md)。Host 提供异步 checkpoint、save_checkpoint、list_checkpoints、get_checkpoint、unload 和 load。

- checkpoint 始终返回原生快照。保存需要 Storage 并严格编码。列表只查摘要，get_checkpoint 显式解码，过期记录仍可读。
- unload 默认仅释放，显式 save_checkpoint=True 时对同一进度先保存后释放。非终态仅允许稳定边界，终态允许直接释放结果。移除驻留实例，不保留空壳，不自动卸载。
- 无 Storage 时 load 接受原生快照，时效由调用方负责。有 Storage 时仅接受 checkpoint_id，校验历史身份与进度。两种模式均拒绝覆盖驻留实例。使用匹配的注册 IR、重新注入的 bindings 与 Core from_checkpoint 恢复原 ID，不自动驱动。
- Host 维护 progress_version，从 0 开始，在每个新稳定执行边界或稳定态成功回复批次递增一次，与历史更新一并保存。多份快照可以对应同一进度。只允许恢复与已保存进度一致的快照，不保证检测尚未写入的进度。

### 8.9 本阶段明确延后的能力

- RuntimeEvent / UserEvent 回调接入与进程内实时订阅延后至 Phase 5 与异步落盘管线统一设计实施；
- 历史回退、Fork、Replay 和自动释放不在 4.1.3 范围内。
- SQLAlchemy `DatabaseStorage` 与跨进程重启恢复延后至 Phase 4。
