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

## 4. 最新 Core 公共接口约束（2026-12-13 同步基线）

以下记录已验收 Core 的实际契约，不代表新增 Host 实现决策。

- Checkpoint 是带独立结构版本的原生 dict，包含复合 Key、tuple、set、公开 Core 类型以及业务对象；仅在无 active drive 的 created/paused/suspended 稳定边界获取。运行中和终态不支持 Checkpoint；终态结果单独处理。load/from_checkpoint 需要匹配的 Workflow ID/Version，恢复时重新绑定 Handler 与 level。Core 当前不提供 Fork、运行中 Checkpoint、State Operation 或 Event Replay 恢复 API。
- Checkpoint/事件只提供语义只读，业务对象及部分容器可能共享引用；不能把冻结的 Event 外壳或浅层 dict 当作历史快照。Codec/隔离必须保留缺失与 None、复合键及需要的类型/引用语义；所需类型与引用语义在 Phase 1 各功能域及 1.6 汇总确定，Codec 与 Storage 具体支持契约在 Phase 2 确认。
- RuntimeEvent 与 UserEvent Handler 为独立同步 Callable；不绑定时不生成相应 Event、不调用相应 Mapper、不推进对应序号。两个序号独立，Checkpoint 保留高水位，恢复不补发历史。RuntimeEvent 有 event_type、payload、timing、has_data/data；UserEvent 仅 invocation_id、sequence、timestamp、type、data。两种 timestamp 为 Unix epoch 微秒；Timing duration 为纳秒。普通 Handler 异常被 Core 隔离并记录，不转为业务失败或 Retry。
- Invocation 构造期间可同步交付 InvocationCreated；Host 接入需考虑 Invocation 尚未登记时的事件。run/resume 可在稳定边界返回而非必然终态；respond 不主动 drive，watch 是当前观察而非历史事件流。Host 应保留 Core 原有控制和 event loop ownership 语义，不能以后台 Task 状态代替 Invocation 状态。
- 待设计（不视为批准）：事件接收失败的可见性与持久化状态、序号空洞及从旧 Checkpoint 恢复时的历史冲突、Memory 历史隔离、原生与编码记录的边界、跨记录内容共享是否有必要。Storage 不以实现通用 Artifact Store 或恢复日志为前提。

## 5. 上层边界

本地 Server 将 Host API 服务化；Workflow UI 提供通用开发调试视图。CLI 可直接使用 Host 或 Storage，也可通过 Server 控制其他进程。Evaluation 可消费标准执行记录。Coding Agent、Agent App 可嵌入 Host 并自行管理业务数据。未来中心化平台在 Worker 内使用 Host，自行负责 Worker 分配、所有权、路由、租约与故障协调；不在 Host 内提前实现这些能力。上述均为上层独立功能，不属于当前 Host 实现范围。

## 6. 功能与数据基础设施的设计依赖

负责人于 2026-12-13 确认（HD-005）：先确定 Host 各功能域的能力、对象关系、数据内容、读写/查询需求、所有权、生命周期及异常语义，再据此设计 Codec、Storage Contract 与数据库表结构。实现顺序仍以数据基础设施为先；不为了编码、数据库或实现便利性改变已确认的合法功能语义。

Workflow Registry、Invocation/Task/Result、Events、Checkpoint/Recovery/Residency、Host Lifecycle 的详细契约在 Phase 1 逐步补充到本文件；统一数据模型与内容重复需求在 1.6 汇总。具体 Codec 格式、类型注册、Storage API、ORM schema、索引及实现策略在 Phase 2 按确认需求设计；不提前选定 Artifact Store 或通用引用系统。Phase 1 为设计阶段，不编写生产代码。

每个重要结论经负责人确认后及时更新本文件及必要的 DECISIONS，不必等待整个 Phase 完成；未决问题明确标记。实现前形成相应 requirements，阶段范围与进度以 [ROADMAP](ROADMAP.md) 为准。

## 7. Workflow Registry（Phase 1.1，部分确认）

已确认（2026-12-16）：当前 Registry 中重复注册直接报错，不隐式覆盖；暂不提供注销接口。Workflow 通常随 Host 启动注册，Registry 生命周期随 Host 结束。重复判定的具体身份键待 Version/Revision 讨论确认，不将 Storage 中已有历史记录等同于当前 Registry 重复注册。

Workflow Metadata 参考 V2 的 Workflow Definition Snapshot 与 Trace UI，保留图、节点及边的检查与输入表单所需信息，裁剪不适用于新 Core 的数据和重复描述。尽可能提供入口输入的结构化描述，以支持未来 UI 的输入示例和表单；具体字段、类型 Schema 生成与外部输入转换契约待确认，不将 UI Schema 变成 Core 运行限制。

待决：是否引入 Revision、历史身份及恢复匹配策略；运行中新增 Workflow 的契约（Agent 生成 Workflow 是候选用例）；Metadata 字段清单、SubWorkflow 分组来源、入口 InputMapping/Map/零参和未知类型的描述方式。V2 的 source/manifest 注册、Session 与旧资源/Command 模型不是自动继承的功能。

### 7.1 Metadata 字段设计稿（2026-12-16，待最终确认）

依据新版 Core main `d5b35d86` 的 workflow.py、compiler/ir.py、compiler/expansion.py、compiler/compiler.py、runtime/runtime.py，以及 V2 AutoAgent/refactor `63a22a0` 的 compiler/snapshot.py、UI WorkflowGraph、DefinitionDetails、RunWorkflowForm、jsonSchema 等实际消费者。以下为功能数据需求，不是 ORM schema、最终 DTO 或实现授权。

- 一份逻辑 Workflow Metadata 支持 Summary、轻量 Graph、按需 Workflow/Node/Edge/Group Definition、Entry Input Schema 查询，不为查询视图重复持久化数据。是否可执行由 Registry 动态判断。
- Workflow：workflow_id、version、failure_policy、entry_node_ids、exit_node_ids、nodes、edges、loop_regions、groups；Metadata 格式版本可考虑。Version/Revision、历史唯一键与注册时间语义仍待确认。
- Node：实际编译 node_id、Operator ID、entry handler 名称/is_async/stream_kind、OperatorContract 的 input/output/chunk 描述及可得 Schema、unit_output_type 与 output_type（仅表达不同语义的阶段结果）、Continuation 名称及 HandlerIR.inputs/is_async/stream_kind；InputMapping、OutputBinding、Map aggregate、Stream reducer、UserEvent mapper 的可读身份或配置存在性；Map max_concurrency、Retry max_attempts/backoff_seconds/retry_on 类型名称、Timeout seconds。只保存描述，不保存 Callable、源码、运行对象或完整 Hook 固定协议 Schema；不重复保存同义 schema。
- Edge：id、source、target、condition 描述/是否配置、是否 control edge（IR.control_edges）。不继承 V2 on=complete/error。LoopRegionIR：id/header_node_id/node_ids/entry_edge_ids/back_edge_id/exit_edge_ids/parent_loop_region_id。
- Group：需要 Core 编译期间输出真实 SubWorkflow placement 身份、parent_group_id、label（placement.id）、child workflow_id/version、直接归属的实际展开 node_ids。保留嵌套与重复 placement 区分，成员以最终保留图为准；不以 slash 前缀猜测。当前 Core IR 无此数据，需独立 Core 改动并经 main 同步。仅描述，不参与执行/恢复。
- Entry Input：零参表示不接收 input；普通无 InputMapping 入口描述 contract.input；Map 无 InputMapping 时描述 list[单元输入类型]；存在 InputMapping 时不将 Operator 输入类型冒充 Invocation 输入，回退到无约束 JSON 描述或后续确认的显式入口 Schema；未知/不可表达类型保留可读描述。Schema 与 Python 对象转换、执行契约分离，Schema 提取失败不阻止合法 Workflow 注册。Pydantic TypeAdapter 是候选方案，不在 Core 添加依赖。
- 不继承 V2 的 Capability/SystemCommand、Signal、Resource、Recovery Mode、Session、旧 Hook Version、重复 contract、私有索引、源码部署；完整原始 Workflow 图不是必需内容。Event、结果、执行计数不属于定义 Metadata。具体 Schema 生成与外部输入转换待确认。
