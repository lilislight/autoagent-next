# AutoAgent Core — 当前设计

## 1. 文档定位与适用范围

本文描述 Core 当前已确认的目标架构与功能语义，按模块组织，不按开发阶段堆叠。实现进度见 [ROADMAP.md](ROADMAP.md)，重要选择及演变见 [DECISIONS.md](DECISIONS.md)。开发规范见[根目录 AGENTS.md](../../../AGENTS.md)。

Phase 1–5 及后续 Core Correctness Fix、User Event Simplification、Core External Interface Simplification、Core Timing Correctness、SubWorkflow Group Metadata、Invocation Result Context、Invocation Runtime Bindings 及重入控制与 SubWorkflow 端点作用域修复均已验收。当前正式 Core 源码验收提交为 `5fde2e5`（2026-12-27 负责人确认，生产源码树 `7da7c6791630ba669b1fb46f5004f72a321143d1`；此前特性验收基线为 `0cdc526` Invocation Runtime Bindings）。DEC-038 确立原生 Checkpoint 与独立 Event Handler；DEC-039 统一实际计时与期限判断；DEC-040 补充静态 Group Metadata；DEC-041 将 Context 纳入默认 Result 产物与 Watch 观察，保留原有执行和恢复协议；DEC-042 确立通用 Invocation 级 Runtime Bindings 与独立嵌套 Invocation 隔离边界（已验收），用于向 Operator 传递不自动进入 Result、Event 与 Checkpoint 的进程内运行期对象引用。Core 在 core-dev 维护，负责人授权本次合入 main 后由 agent-rebuild 和 host 通过 main 同步。实施与验收进度见 ROADMAP。

依据：
- [Phase 2 需求](requirements/PHASE2.md)及[验收报告](reports/REPORT-INVOCATION-CONTROL.md)。
- [Phase 3.1 需求](requirements/PHASE3.1.md)、[综合审查](reviews/PHASE3.1-REVIEW.md)、[语义保护补充审查](reviews/PHASE3.1-SEMANTICS-REVIEW.md)。
- [Phase 3.2 需求](requirements/PHASE3.2.md)：Invocation Interaction，补充 Respond 与 Watch，扩展 Run 准入。
- [Phase 4.1 需求](requirements/PHASE4.1.md)：Node 完成与 Edge/调度结算的语义分离。
- [Phase 4.2 需求](requirements/PHASE4.2.md)：Runtime Event、记录级别与 Sink；[Phase 4.2.1](requirements/PHASE4.2.1.md) 修复及性能优化、[最终报告](reports/REPORT-PHASE4.2.1.md)。
- [Phase 4.3 需求](requirements/PHASE4.3.md)：Node 分阶段 User Event Mapper；[Phase 4.3.1](requirements/PHASE4.3.1.md)：统一 EventSink、类型化配置及修复。
- [Core Simplification 分阶段需求](requirements/PHASE4.3.2-4.3.6.md)、[最终修复审查](reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md)、[综合实现报告](reports/REPORT-CORE-SIMPLIFICATION.md)：Native Data、所有权、Live Context、类型元数据与全局防御性审查。
- [Phase 4.4.0 原型需求](requirements/PHASE4.4.0.md)：历史独立实验，不是当前生产契约。
- [Phase 4.4 需求](requirements/PHASE4.4.md)：历史验收的稳定边界 Checkpoint、Unload/Load 与 JSON Serialization。
- [Core External Interface Simplification](requirements/CORE-EXTERNAL-INTERFACE.md)：当前批准的外部交互边界，替代历史需求中 Codec、EventSink、LoggingEventSink、JSON Checkpoint 相关契约；其余仍有效。
- [Phase 5 需求](requirements/PHASE5.md)：编译期 SubWorkflow，沿用 V2 展开语义（已验收）。
- Phase 1 的[基础验证](reports/REPORT.md)、[整合与稳定性](reports/REPORT-CONSOLIDATION.md)、[数据处理](reports/REPORT-DATA-PROCESSING.md)和[失败策略](reports/REPORT-FAILURE-POLICY.md)报告，及公开定义、源码与行为测试。
- 已确认的历史设计讨论。历史材料未能完全恢复的地方不凭空补足，不把新推测写成已批准的设计。

后续已批准的设计覆盖旧需求中相冲突的部分；历史文件仍保留原貌。审查中尚待负责人确认的细节明确标为待对齐，不因归档而升级为已批准需求。

## 2. 定位、目标与职责边界

Core 是独立、AI-agnostic、可控制、可观测、面向未来可恢复的 Workflow 执行内核。最基本的职责是：定义并编译 Workflow、执行单个 Invocation、管理它的逻辑执行状态和业务数据生命周期。支持 Python 同步/异步 Operator，不依赖 LLM、Agent 或特定应用。

- 追求稳定、轻量、高性能、职责单一；同一功能使用一致的执行语义和尽量统一的执行路径。
- Core 定义执行语义，不管理 Workflow/Invocation 集合、注册表、版本选取、Worker、线程池调度、部署和远程路由。
- Host 或其他外部层管理 Invocation 对象的创建与保留、传输、持久化、历史、应用权限及业务编排。
- Core 不依赖数据库、网络协议、HTTP 服务、LLM Provider、Agent SDK、UI、Session/Conversation 或应用基础设施。
- Spawn、AwaitHandle、AwaitWorkflow、CheckStatus、Signal、Mailbox、Timer、Select 及跨 Invocation 关系和生命周期协调由外部组合实现。普通 Operator 可直接调用通过普通 Python 方法、对象或闭包提供的外部依赖；不向 RuntimeAPI 增加外部服务接口、注册表或依赖容器，服务对象由外部管理，不承诺将其作为可恢复业务数据；普通执行不检查业务对象可恢复性。Signal/Mailbox 等可在未来 Web Prototype 验证，不规定外部系统架构。
- 本地与未来远程执行遵循同一业务语义。优先独立 Invocation 及跨 Worker 的 Workflow 调用，再考虑节点级分布式执行；当前不提供这些基础设施。
- 设计语义优先于内部方便性。不可因性能、静态分析或当前无用例擅自禁止原本合法的组合；应维护已约定的执行协议与合法行为的正确性。

### 2.1 SDK 信任边界与简化原则

- Core 是面向可信开发者的 SDK，而非不受信任 Python 的沙箱。公开契约约束开发者；违反语义只读、所有权转移或业务类型声明属于用户代码 Bug，不为全面拦截此类误用增加运行成本与复杂度。
- 原生 Python/Pydantic 优先；只读是语义而非自定义物理包装。所有权是生命周期及合法修改的责任，不等于冻结或深拷贝。框架不得通过自身合法操作污染业务值或已发布成果。
- 信任已声明业务类型与用户构造对象；不验证普通业务输入/输出/Chunk 的类型、字段、值形状或可序列化性；不做上下游业务类型兼容推导。保留调用协议、控制、调度及原子提交所必要的结构验证。明确非法与无法证明合法必须区分。
- 执行、结构投影/恢复与序列化分离。Core 不提供 Codec，不参与编解码；正常执行和原生 Checkpoint 不要求业务值可序列化。外部在实际编解码时负责格式、类型支持与失败处理。
- 对整个 Core 适用最小必要机制原则：区分执行正确性、协议错误、开发者误用防御；不因性能或实现便利新增限制，不以防御为由破坏正常 Python 行为。保留有效的错误归属、异常传播、控制和观察语义。
- 删除已被替代的机制、导出、测试及依赖，不维持并行旧/新路径；分阶段过渡项必须明确最终清理阶段，不因简化而提前引入新的抽象。

## 3. 核心概念与模块关系

| 概念 | 含义 |
| --- | --- |
| Workflow | 静态有向图定义，由 Node、可选 SubWorkflow、Edge 与 Workflow 级策略组成 |
| SubWorkflow | 定义层直接嵌入 Workflow 的组合占位符，编译期展开，不是 Runtime 执行类型 |
| Operator | 可复用执行能力，包含 Entry Handler、类型元数据和可选命名 Continuation |
| Node | 在 Workflow 中使用一个 Operator，并配置 Hook、Map、Stream、Retry、Timeout 等策略 |
| Edge | 从 Source Node 到 Target Node 的连接，可带同步 Condition |
| WorkflowIR | Compiler 产生的不可变、可复用执行定义，包含调用协议、类型元数据、拓扑和循环信息 |
| Invocation | 外部持有的一次独立逻辑执行对象，具有稳定 ID；加载时持有 RuntimeState，卸载时不持有运行状态 |
| Occurrence | Node 在具体执行 Scope/循环轮次中的一次逻辑出现 |
| Unit | 独立适用 Retry/Timeout 的执行单元；普通 Node 一个 Unit，Map 每项一个 |
| Attempt | Unit 的一次尝试，可含多个连续 Segment；Retry 创建新 Attempt |
| Segment | Entry 或某个 Continuation 的一次执行，正常返回、挂起、失败或取消结束；流式终段包含消费与规约 |
| Scope | 调度依赖与循环轮次的隔离边界 |
| RuntimeState | Invocation 内部权威逻辑状态，不是完整历史记录 |

```text
Workflow / Operator / Type Metadata
                |
             Compiler
                |
       immutable WorkflowIR
                |
    Invocation / RuntimeState
          /              \
    Scheduler          Executor
   依赖与路由          Handler 与策略
          \              /
       Runtime 协调执行、结算、数据所有权
                |
        InvocationResult
```

这些是语义职责，不要求每个概念都对应独立 class，也不要求新增通用状态机、事件系统或每次执行的历史对象。Scheduler 决定可执行工作、依赖与 Scope 变化；Executor 执行 Handler、Hook 和策略；Runtime 统一控制准入、驱动、结算、状态发布与资源释放。

## 4. Workflow 定义与 Compiler

### 4.1 定义模型

- Workflow 由 ID、Version、Nodes、Edges 和 FailurePolicy 组成；Version 由开发者管理，并传递到 WorkflowIR。支持 DAG、条件分支、Join 和可约循环，包含合法嵌套及共享 Header 的循环。
- Node 持有 Operator，可独立配置 InputMapping、OutputBinding、Map、Stream、RetryPolicy、TimeoutPolicy；Edge 可配置 Condition。没有单独的 LLM/Tool/System Command 执行类型。
- Workflow 可通过 SubWorkflow 占位符直接嵌入其他 Workflow，定义层复用在编译期展开，详见 §4.3。
- Workflow 拥有结构性入口和出口。存在多个结构入口时，Invocation 创建需显式选择入口；结果按结构出口 Node ID 组织，不按是否只有一个出口改变类型。
- 运行期间不动态修改已经编译的图。多个 Invocation 可共享同一 WorkflowIR，但输入、Context、运行状态、结果和控制彼此独立。

### 4.2 静态编译

Compiler 负责定义合法性、标识和引用、Hook/Handler 调用协议、策略组合与图拓扑检查，识别 DAG、循环区域、Back Edge、Scope 与边界关系。可静态拒绝明确违反既定契约的定义；不可约多入口环、无法由合法循环结构解析的环不属于已支持拓扑。

- 无 InputMapping 的单数据连接直接传递上游业务值，不检查上下游业务类型兼容性或自动转换。显式映射负责实际输入构造，多数据输入的 Join 使用映射；无需数据的零参数控制 Node 不需要保留上游业务载荷。
- Entry 为零或一个业务输入参数；Continuation 为两个位置业务参数。普通、异步与流式形式有明确契约。
- 保留 Input、Output、Chunk 以及 Continuation 两参数的类型声明为元数据；允许显式 Any。保持原有零/单业务参数与双参数 Continuation 调用协议，不引入 CallArgs、自动解包或多参数绑定。缺失注解的现有合法显式声明用法须有迁移路径；不再要求推导共同业务输出类型或检查注解兼容性。类型信息供外部 Schema 与未来 Serialization 使用，不参与普通业务执行。
- Suspension 是控制结果，不属于最终业务输出。仅挂起的 Handler 不要求产生终态业务值。
- 已有明确调用协议时，不能仅因业务注解无法解析或无法证明业务类型兼容而禁止合法流式 Continuation，或要求证明动态目标和分支终止。缺失 Schema 能力不是执行错误。合法长期挂起无须终止 Handler。不得为了预判无 Continuation 的非法返回而额外增加未批准的静态禁令；实际非法 Suspension 仍需拒绝。
- 编译结果应可复用，不为每次 Invocation 重复编译或重新解释不变的定义。具体索引、图算法及内部结构以源码为准。

### 4.3 编译期 SubWorkflow（Phase 5 已确认设计）

沿用 [V2 expansion.py](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/compiler/expansion.py) 的编译语义，适配当前声明式 Python 定义与 Native Data Model。SubWorkflow 引用 Workflow 对象，具有实例 ID 和可选的入口、出口选择器。它可与普通 Node 混合定义、嵌套、重复复用，不带独立执行 Hook、策略或 UserEvents。外层 Edge 正常连接占位符。

- Compiler 在普通编译前递归展开，按嵌入实例路径使用 `/` 限定 Node/Edge ID，父边保留其定义层 ID/Condition 并重写真实端点。保留声明顺序，不修改源定义或复制 Operator。允许重复引用，拒绝真实递归、实际 ID 冲突与非法端点；边端点仅在当前定义层直接声明或合法向下展开的相对路径中解析，禁止跨外层/祖先/兄弟作用域或借自身挂载前缀意外连接（可达子图上的越界未知端点统一报 `EDGE_ENDPOINT_UNKNOWN`）；不为命名便利限制原有合法普通图。
- 每个嵌入选一个结构性入口和一个可达结构性出口；单候选自动选择，多候选明确选择，无效选择报错。先按选定入口的结构可达性裁剪节点/边，再选择出口；可达非法引用仍验证。选择出口仅重写外部出边，不裁剪其他可达出口、不隐式 Join、不要求选定出口必然执行。嵌套边界使用定义层局部 ID 递归解析，最终完整图重新分析入口出口、Loop 与调度索引。
- 保留 V2 的 Hook 局部身份原则：InputMapping.incoming 用真实来边的作者定义 Edge ID；Condition.source_node_id 用该边原定义的 source ID（从占位符出发仍为占位符 ID）。编译期生成必要的最小适配，不恢复 V2 全局 Output Lookup。按 Node 在编译期检查全部结构入边的作者局部 Edge ID；若存在重复，该 Node 的整个 incoming 固定使用全局展开 Edge ID，不随实际激活边切换，不增加别名或覆盖数据。普通未嵌入图行为不变；真实调度、错误、Event、Result、Checkpoint 均使用全局展开 ID。
- 不建立子 Invocation、Context、Scope、FailurePolicy、独立状态或虚拟入口出口；所有内部 Node 共用原 Invocation 的 Live Context，正常 Hook、数据所有权、失败策略、Map/Stream、Retry/Timeout、Suspension/Continuation 按现有契约。嵌入入口消费实际父边数据，只有真正 Invocation entry 使用 invocation_input，不自动虚构子输入映射。
- 同一确定性展开图按现有 Workflow ID + Version 与 Checkpoint 机制恢复，不新增版本/指纹或子图管理事件。编译后的普通执行路径不增加子图状态机、重新展开或额外历史数据。

具体公开定义、展开与测试要求见 [Phase 5](requirements/PHASE5.md)、DEC-035。实现细节以最小机制为原则；不引入动态 Operator、Spawn/Await 或 V2 旧架构。

#### 4.3.1 SubWorkflow Group Metadata（已实现并验收）

- WorkflowIR 增加 `groups: tuple[WorkflowGroupIR, ...] = ()`，保留既有构造兼容性。公开只读 WorkflowGroupIR 包含 id、parent_group_id、label、workflow_id、workflow_version、node_ids；表示一次静态 SubWorkflow placement，不是 Workflow 注册身份、普通 Node 或执行 Scope。
- id 由真实 placement 路径确定性、无歧义地生成，在所属 WorkflowIR 内唯一；顶层 parent_group_id 为 None，嵌套指向直接父 Group。label 为 placement 原始 ID，workflow_id/version 为被引用定义的声明值，仅作描述，不增加编译合法性或类型校验。Group 和 Node 处于不同身份空间。
- node_ids 为直接归属该 Group 且在最终展开图中实际保留的 Node ID，按确定性声明顺序；不包含子 Group 直接拥有的节点。根层普通 Node 无 Group。随既有逐层展开、可达裁剪传递真实归属；不得仅从最终全局 ID 或 slash 前缀推导归属。保留有有效后代的无直接节点 Group，移除整棵无保留节点的 Group 子树；Exit 选择不裁剪其他可达出口。
- Metadata 仅存在编译结果，供 Host/UI 消费，不参与 Scheduler、Executor、Invocation、Event、Checkpoint 或恢复；不新增运行期状态、每 Invocation 的 Group 复制、独立索引或管理器。共享已有 IR，不改变合法图、实际 Node/Edge/Loop ID、Hook 局部身份或执行契约。保持现有迭代式深层展开能力。具体见 DEC-040、[维护需求](requirements/SUBWORKFLOW-GROUP-METADATA.md)。

## 5. Scheduler 与 Scope

Scheduler 在已编译拓扑上解析依赖，决定 ready 工作、路由、Join、循环及其 Scope 的进入、推进、关闭，不负责执行 Operator。

- 边的解析区分选中、正常不选中与失败依赖；正常 Skip 不是错误。输入按实际选中的边 ID 交付。多入边 Join 等待必要的边解析，不因某个分支暂时没有任务或被挂起而错误结算。
- 普通 Node 未配置映射时可直接消费合法单一输入；零参数 Node 可作为控制节点进行路由/Join。
- Loop 以 Scope 隔离每一轮。保留自环、合法嵌套、跨层 Back Edge/Exit、共享 Header 的合法兄弟循环切换与 Join 行为；独立分支不应被其他轮次的输出污染。
- 进入有效循环后需有合法 Back Edge 或 Exit 决策。互斥的继续/退出、关闭不一致的 Scope 等确切控制冲突属于 LoopControlError；不得通过额外图形限制替代调度正确性。
- 跨 Scope 的退出与兄弟循环的未完成依赖按实际边界结算；不得提前向外部 Join 发布永久 Skip，导致后续合法输入丢失。
- 已确认失败的 Scope 按 FailurePolicy 完成当前仍允许的工作，不能继续下一轮或经失败边界切换兄弟 Scope；向外传播失败，独立 Scope 可继续。健康 Scope 后续合法选择兄弟循环仍允许准入，不因该静态 Region 曾有失败入口而永久禁止；同一已失败结算的下游逻辑依赖不能因迟到解析复活，真实独立新 Scope 不受历史失败限制。正常 False 及失败传播按真实依赖与边界结算，不设置共享 Header 专用失败策略。R4 验收确认：continue_running_branch 下，处于父 Scope 的共享 Header 已独立结算的直接出边（含 False）保留其正常结果，不因失败兄弟而撤销；位于实际失败 Scope 内的出口仍服从该 Scope 的失败结算。仅按真实归属处理，不为 Header 数量或 True/False 建立特例。
- 挂起或 response-ready 的 Attempt 仍是未完成工作；没有活跃 Task 不等于 Node、Scope 已完成。保留必要的依赖和当前轮次状态，已关闭且无消费者的 Scope 及时释放。
- 真正无法推进的调度状态为 Stall；合法的外部挂起不是 Stall，也不能掩盖已可确认的独立 Stall。不要求预测任意未来业务条件。

## 6. Executor、Hooks 与执行策略

### 6.1 基础执行

使用调用者的 asyncio event loop。同步 Handler 直接调用，异步 Handler 正常 await；同步/异步 Stream 采用对应迭代方式。Core 不强制后台线程、不默认将同步代码转线程池。同步代码可能阻塞所在 event loop，取消/超时是协作式的。

保持统一执行语义和路径；不为普通执行引入不必要的任务、对象、序列化或未使用策略成本。Node 的完成以 Runtime 确认最终业务输出并成功提交 OutputBinding（如有）为准，不是 Handler 单纯返回，也不依赖后续 Edge Condition 或调度结算成功。Node 完成与路由结算是不同的逻辑事实，可在同一同步执行路径中连续处理，不要求独立 Task、公开中间状态或额外调度边界。

### 6.2 Hooks

| Hook | 输入与职责 |
| --- | --- |
| InputMapping | 读取 Context、按边 ID 的选中输入及适用的 Invocation input，构建 Node 输入 |
| OutputBinding | 读取最终 Node output 与 Live Context，返回 Set/Delete Patch 或 None |
| Condition | 读取 Context、Source Node ID、最终 output，返回 bool 决定边是否选中 |
| Aggregation | 读取 Context、Map prepared inputs、按输入顺序的 outputs，产生聚合结果 |
| StreamReducer | initial / add / finish，使用 StreamContext、Attempt 内状态及 chunk |

所有 Hook 同步执行，不提供在 Hook 内部 Suspend 的新边界。所有 Hook 的业务输入与 Context 均为原生对象、语义只读，不复制、不冻结。OutputBinding 只返回 Patch；Runtime 在同步结算中原子提交，后续 Condition 能看到写入；若 Binding 或 Patch 协议验证失败则不提交，若之后 Condition 失败，已提交 Context 不回滚，Source Node 保持 completed；失败属于具体 Edge。各出边独立评估，Condition failure 后的评估与路由结算遵循 FailurePolicy：fail_fast/continue_running_node 停止后续评估及新准入，continue_running_branch 继续评估其他边并结算成功选边及实际失败依赖。仍遵守 Join、Scope、Loop 边界等调度规则，不激活依赖不完整的后继；不要求逐边物理提交。已完成工作的正常结算可在 pausing 期间进行。

### 6.3 Map

- Map 消费 list，以每项为 Unit，max_concurrency 控制实际运行 Unit/Segment 的容量，不限制整个 Invocation 的并发度或未解决 Suspension 数量。
- Unit 完成顺序可不同，结果仍按原输入顺序；无聚合则构造有序结果，有聚合则全部必需 Unit 成功完成后执行 Aggregation。空 Map 按空输入/输出规则结算并可聚合。
- Retry Backoff 和已接受 Suspension 释放运行容量；其他合法 Unit 可以继续。Continuation 恢复按普通准入重新获得容量，不跳过控制及失败策略。
- Unit/Attempt 执行进度隔离；业务输入可按语义只读共享，Core 自身不得修改传入的 list 或发布的结果。失败与取消按既有整个 Node 的结算、清理语义处理，不新增部分成功的 Map 策略。恢复不得重跑已完成 Unit 或 InputMapping。

### 6.4 Stream

- StreamReducer 在每个新的流式 Attempt 调用 initial 取得新状态，add 可原地更新或返回新状态，finish 产生最终结果。每次 yield 的 Chunk 和最终结果均转移所有权，不防御性复制或业务校验；Chunk 语义只读，Generator 不再修改已 yield 的对象或共享子对象。中间 reducer state 是每次 Attempt 独立的局部可写状态，直接传递，无类型限制，不要求可序列化；Retry 重新 initial。
- StreamContext 提供原 Unit input 和 Live Context；不能将上一 Segment output 隐式替代原始 Unit input。
- 可先执行普通 Entry/Continuation 并挂起，最终进入流式 Continuation；配置 Stream 的成功终段必须满足流式契约。
- 流式 Segment 消费完整流及规约，不允许在 Generator/Async Generator 中 Suspend，不支持部分流续体或持久化生成器栈。失败、超时、取消及 Retry 正确关闭旧迭代器，重新尝试从 Entry 开始。

### 6.5 Retry、Backoff 与 Timeout

RetryPolicy 的 max_attempts 包含第一次；retry_on 控制可重试的异常类型，backoff_seconds 是两次 Attempt 的实际经过时间间隔。可重试的 Operator/Timeout 失败不会立即成为最终 Node error。Core 执行协议违规、Hook、聚合等错误保持既有不可重试语义。重试从 Entry 开始并复用固定的语义只读 Unit input 和完整执行预算；Context 为实时读取，不保证不同 Attempt 观察相同 Context，不从失败续体开始；旧 Suspension 失效。

Backoff 不属于执行时间。暂停期间继续经过，到期后在允许执行时立即具备重试资格；未到期只等待剩余时间。稳定边界不保留活跃 timer。Core 使用标准库高精度单调时钟（perf_counter_ns）判断实际经过时间及 Timeout/Backoff deadline；asyncio 仅提供协作式等待、唤醒与取消，唤醒可能早于或晚于真实 deadline，提前唤醒不得提前取消或准入 Retry。Checkpoint 继续使用可跨进程恢复的相对时间，卸载期间 Backoff 继续经过，加载时重建本地 deadline，不直接复用旧单调时钟原点。

TimeoutPolicy 作用于 Attempt，不是整个 Node、单个 Segment 或 Invocation。

| 经过时间 | 是否计入 Attempt Timeout |
| --- | --- |
| Entry/Continuation 实际执行，包括普通 await | 是 |
| Stream 消费及 Reducer | 是 |
| pausing 期间仍在执行的 Segment | 是 |
| 调度、Map 容量及 ready continuation 等待 | 否 |
| 等待外部响应、已稳定 paused | 否 |
| Retry Backoff | 否 |
| 外部 Resume Response 协议校验 | 否 |
| 普通最终 Output 接受及结算 | 否 |
| Suspension 返回后的控制协议校验及登记 | 否 |

累计预算不因 Resume 重置；Retry 才开始新预算。已超出执行预算不能接受普通完成或挂起。同步执行无法被强制中断，按实际 deadline 判定；未超时时用户自己抛出的 TimeoutError 保留原业务异常语义。在 Handler/Stream 执行阶段，已超过实际执行 deadline 的普通业务异常按 Timeout 归类；Core 产生的 RuntimeAPI 契约违规保持契约失败且不重试，已确定的其他契约错误维持原分类。真实 Core 缺陷和 native cancellation 保留传播语义，不因超时而吞掉。实际 deadline 到达后不得接受迟到结果或开始后续 Stream 业务消费/规约，必要的迭代器清理仍须完成；不得以 timer 未触发或业务捕获取消为理由接受迟到结果。无需抢占同步执行，不引入额外执行模式。

**验收对齐：** 依据 R1/R3/R7 的修复与 Phase 3.1 最终验收，Handler/Stream 执行结束时结算预算，普通最终 Output 接受及 Suspension 控制协议校验均在预算之外；合法控制结果才登记挂起，不额外校验业务载荷。此规则替代历史 PHASE3.1.md §10 中将 Suspension 校验计入预算的条款。外部业务挂起的等待期限不属于 Attempt Timeout，由外部系统决定何时提供合法 Response。

## 7. Invocation 与 RuntimeState

Invocation 是公开执行实体，Runtime 是内部协调机制；Core 不提供公开多 Invocation Runtime Manager。

- 创建时接受 Workflow 或 WorkflowIR、输入、初始 Context、可选结构 entry 和 invocation_id。校验创建协议并取得业务数据所有权，不递归复制或校验业务值；生成 ID 或使用调用方 ID。创建不启动执行或后台 Task。区分无输入与显式 None。
- 创建、加载及从 Checkpoint 构建时均可接收可选 `bindings: Mapping[str, Any] | None = None`（仅校验顶层 `str` 键并浅隔离顶层容器，值原样借用）。`bindings` 用于传递进程内外部运行期对象，Core 不自动将其采集、记录或发布至 `Context`、`InvocationResult`、`watch()`、`RuntimeEvent`、`UserEvent` 或 `checkpoint()`（开发者主动作为业务值传递时遵守既有原生业务数据契约）；在 `unload()` 与终态立即释放，Core 不负责调用其清理方法。
- 第一次 drive 绑定 owning event loop；同一 live Invocation 不提供直接跨线程/跨 loop 操作。独立 Invocation 可在不同 loop/Worker 上由外部驱动。
- 一次只允许一个 active drive，调用方持有 drive 生命周期；Core 不创建需要外部管理的 Invocation 级 detached background task。
- RuntimeState 持有唯一权威逻辑状态：生命周期、依赖和 Scope、Context、必要当前执行进度、有效挂起与待消费响应、累计提交出口和真实确认错误。不将内部状态直接暴露为可变对象。
- 执行资源（Task、Coroutine、Slot、Timer 等）与逻辑状态分离。Unit 可以在未结束时没有物理 Task；保留必要进度即可重新驱动。
- 不保存无消费需求的历史 Attempt/Segment/Occurrence 快照，也不为了状态验证引入通用内部迁移框架。Checkpoint、Unload/Load 见 §12.4；事件历史由外部管理。

## 8. Invocation 生命周期与 Control

### 8.1 公开契约

```text
Invocation(workflow_or_ir, input=..., context=..., bindings=..., entry=..., invocation_id=...)
    id
    result
    async run() -> InvocationResult
    async pause() -> InvocationResult
    async cancel() -> InvocationResult
    async resume(responses) -> InvocationResult
    respond(responses) -> None
    watch() -> AsyncIterator[InvocationResult]
    checkpoint() -> dict[str, Any]
    unload() -> None
    load(checkpoint, ..., bindings=...) -> Invocation / 原对象加载
  from_checkpoint(workflow_or_ir, checkpoint, ..., bindings=...) -> Invocation
```

以上为概念形状，具体可选参数/类型以公开定义为准。构造提供 input，run 不再传 input。run 驱动 created、paused 或 suspended 到实际稳定边界；resume 原子接受响应并驱动或等待现有 drive；respond 同步接受响应，不启动 drive、不等待结算。result 为综合只读查询，watch 为其变化通知入口，不额外保留旧 status-only 查询。

| 状态 | 含义 |
| --- | --- |
| created | 构造完成，尚未执行 |
| running | 已接受 drive，不要求此刻已有物理 Handler |
| pausing | 已接受 Pause，停止新 Segment 准入，活跃工作结算中 |
| paused | 显式安全暂停，仍有合法待执行/等待工作 |
| suspended | 自然挂起形成的稳定停驻边界；进入时无可推进的合法工作但存在有效 unresolved Suspension；停驻期间可接受响应形成待消费 Continuation，不自动启动 drive |
| cancelling | 已接受 Cancel，未完成工作和资源清理中 |
| completed | 自然成功终止 |
| failed | 自然失败或 Core 缺陷关闭执行 |
| cancelled | 取消实际结算 |

生命周期在准入或实际结算时发布，不依赖任务碰巧何时开始运行。区分进入 suspended 的自然结算条件与停驻后的外部输入更新：即使全部请求已回复，仍保持 suspended，直到显式 drive 或其他合法控制改变状态；待消费工作不等于已接受 drive。仅构造 async coroutine 不算接受控制。没有 failing、settling 或 ready Invocation 状态。终态不可再次驱动。Loaded/Unloaded 是驻存状态，不是新的执行生命周期状态；卸载后无 RuntimeState，执行控制、响应与实时状态查询需先 Load，详见 §12.4。

### 8.2 严格 Control Matrix

| 当前状态 | run | pause | cancel | resume | respond |
| --- | --- | --- | --- | --- | --- |
| created | Accept | Reject | Accept | Reject | Reject |
| running | Reject | Accept | Accept | Accept | Accept |
| pausing | Reject | Reject | Override | Reject | Accept |
| paused | Accept | Reject | Accept | Accept | Accept |
| suspended | Accept | Accept | Accept | Accept | Accept |
| cancelling | Reject | Reject | Reject | Reject | Reject |
| completed / failed / cancelled | Reject | Reject | Reject | Reject | Reject |

Accept 仅代表生命周期准入，仍须检查所有权、参数与冲突；Reject 抛可区分的 InvocationControlError，不修改状态或追加业务错误；Override 仅 Cancel 覆盖未完成 Pause。没有隐式 Merge/No-op。不同合法 Resume 批次可共同等待同一 drive 的结果，不是重复 Run。

run/pause/cancel/resume 等待真实稳定边界结果，而非仅 ACK；respond 仅在整个响应批次已接受后返回 None，不等待后续执行。拥有执行环境的实际接受/提交顺序决定竞争结果，外部请求发送时刻不决定内部顺序。已确认业务失败不改变 Control Matrix。跨进程请求去重、重试、fencing、传输与结果存储由外部管理。

### 8.3 Pause 与 Cancel

- Pause 的边界为 Segment：停止新 Node、Map Unit、Retry Attempt、ready Continuation 的准入；已执行 Segment 正常完成、失败或挂起，允许必要发布及调度结算。Pause 不因暂停本身取消活跃 Segment，也不等外部 Response 或未来 Backoff deadline。
- 显式 Pause 优先于自然 Suspend；仍有合法剩余工作时返回 paused（包括全部是挂起）。suspended 可直接 Pause。若无合法工作，则正常 completed/failed，不能制造虚假可恢复状态。
- paused 后 run 清除暂停；如果只剩外部挂起，返回 suspended。suspended 后允许显式 run，包括没有已接受 Response 的情况；遵循正常 drive、调度与自然结算，不制造工作、不重复执行、无可推进工作时自然返回 suspended，不额外报错。
- Cancel 为永久终止，停止准入、取消未完成任务/等待、失效 Suspension、丢弃未消费响应、等待合作式清理。保留已提交结果、已确认错误和既有 Context 效果；被放弃的工作不得再正常发布。
- 显式 Cancel 与 native asyncio drive cancellation 共享清理语义；前者正常返回 cancelled，后者清理后向 drive caller 传播 CancelledError。未被 Core 接受的控制不保证生效；已接受控制的单纯 waiter 被取消，不撤销该操作或取消别人的 drive。
- 稳定边界不保留活跃执行栈、执行 Task 或 Timer；必要业务数据和逻辑状态可留存。外部 Watch 等待者不是执行资源，不参与稳定边界判定。同步代码无强制抢占保证，也不保证撤销外部副作用。

## 9. Runtime API、Suspend 与 Continuation

普通 Operator 均可从当前执行上下文获得 RuntimeAPI，不因未注册 Continuation 而失去访问权限。API 仅作用于当前 Segment/Attempt；同一 Task 内嵌套调用及普通 await 可使用，派生 Task 不自动取得该能力，过期 Segment 不可操作其他状态。不暴露可变 RuntimeState。同一有效流式 Segment/Task 的 Reducer、Chunk Mapper/Event Handler 保留当前 RuntimeAPI 可见性（可读 `bindings`）；流式 Segment 始终不能 Suspend，不增加逐 Chunk 的访问隔离。`RuntimeAPI.bindings` 以只读 `Mapping[str, Any]` 返回当前 Invocation 的运行时绑定（未配置时为空映射），遵守与 `RuntimeAPI.current()` / `suspend()` 相同的活跃 Segment 与 Task 归属校验，且不在过期 RuntimeAPI、Suspension 或派生 Task 上滞留绑定集合引用（已合法取得的映射与对象引用不事后撤销）。普通同步 Hook（InputMapping/OutputBinding/Condition/Aggregation）与非流式阶段 UserEventMapper 不获得 RuntimeAPI，Hook/Event Context 不新增 bindings 字段。独立创建并执行的嵌套 Invocation 与外层 RuntimeAPI 及 bindings 严格隔离（构造初始化、驱动、控制/响应及状态管理边界内临时隔离外层上下文并正常/异常恢复；内层不继承外层 bindings；result/watch 只读观察不遮蔽调用方上下文）；编译展开的 SubWorkflow 属于同一 Invocation，共享其 bindings。

```python
def prepare(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(
        request={"action": "confirm"},
        output=value,
    )

def confirm(output: int, response: bool) -> int:
    return output if response else 0

op = Operator("prepare", prepare, continuations={"confirm": confirm})
```

- 显式返回 Suspension 控制结果才触发挂起；只构造、不返回，不发生执行效果。不是异常跳转、持久化 Python stack、保留 Future 等待或重新运行 Entry 模拟续体。
- request 为外部可见等待请求（原生业务值）；output 是传给选定续体的 Segment Output，不是 Node/Invocation Output；response 来自外部 respond 或 resume。Continuation 参数顺序为 output、response。
- 命名 Continuation 属于 Operator 静态声明；只有一个可省略名称，多个必须明确，实际不存在/错误目标拒绝。可重复选择、选择其他合法续体或自身；不要求静态证明终止。
- 返回控制结果后校验来源、目标及控制协议，取得 request 和 segment output 所有权，合法才登记唯一 Suspension ID，释放当前 Segment 的执行容量；不进行最终输出绑定、路由或后继激活。已消费、取消、失效 ID 不可再接受响应。
- 仅保留当前必要输出、请求、未消费 Response、Continuation 身份和相关逻辑进度。不保留调用栈、任意 Closure 或旧 Segment 链。
- 单个 Attempt 可反复挂起/恢复；不增加 Retry 次数、不重新执行 Entry，不开始新 Occurrence。

### Batch Response 接受与 Resume

- 接受非空 Suspension ID → Response 映射，可只响应任意子集；显式 None 是业务响应值，遗漏不代表响应。
- 先验证整个批次的身份、目标状态、冲突及响应批次结构（不校验业务 Response 类型），再原子接受所有 Response 和 ready 转换；任何一项无效则全部拒绝且不改变状态。原子性仅针对接受，不涵盖续体业务执行或外部副作用。
- 接受后从公开 unresolved 集合移除已响应 ID，必要数据保留至执行消费；重复/竞争不能消费同一 ID 两次。
- respond 是同步 response-only 操作，在 owning event loop 内完成上述共享接受逻辑。running 时唤醒已有 drive；pausing 时允许接受但不越过暂停准入；paused/suspended 时保持原状态，不启动 drive。成功即返回 None，拒绝抛 InvocationControlError；不创建新的后台 Task，不等待执行。
- paused/suspended 上的 resume 清除暂停或离开挂起边界并启动唯一 drive；running 上向现有 drive 提交合法 ready continuation 并唤醒；pausing 不准入 resume。不得开启第二 drive 或绕过正常调度。resume 保持 Phase 3.1 的原子接受并驱动/等待语义，复用同一接受逻辑，不要求通过两个公开调用实现。
- Resume 等待同一 drive 下一真实稳定边界；可能仍有其他或新产生的 Suspension，也可能因合法 Pause、Cancel 或失败进入对应边界。已接受控制的等待者共享逻辑结果，不重复执行或复制大载荷。
- 不要求回复全部挂起才执行任何一个已接受的 Continuation。待消费 Response 是权威逻辑进度的一部分，稳定 paused/suspended 仍须保存原 Attempt、目标续体、Segment Output、Response、剩余预算等必要状态；Checkpoint 必须完整恢复该进度，不能重复 Entry、重复接受或丢失回复。消费/失效后按实际消费者释放，不建立响应历史。
- 等待期限、外部定时、Signal/Mailbox、自动响应及何时重新 drive 由外部基于 Request、respond、resume、run 和 watch 组合。

## 10. Failure Policy、错误与自然结算

FailurePolicy 在 Runtime 确认最终 Node failure 或 Edge Condition failure 后生效，不是每个可重试 Attempt 的异常。Edge failure 不将已完成 Source Node 改为 failed；错误记录能独立标识失败 Edge，Source Node 与 Scope 仍可作为定位信息。

| 策略 | 剩余工作 |
| --- | --- |
| fail_fast（默认） | 停止准入，取消所有未完成工作（含 suspended/response-ready），清理后 failed，除非已接受 Cancel 决定结果 |
| continue_running_node | 不再准入新 Node；已开始的合法 Node 可完成剩余 Unit、Retry、Continuation，尊重 Pause；成功 Binding 可发布，但失败后不再路由后继 |
| continue_running_branch | 传播真实失败依赖，阻止受影响路径及循环继续；同一已完成 Node 的其他成功出边、独立合法分支及其挂起可以继续，仍遵守 Join/Scope 依赖 |

- 两种 continue 策略下合法 Suspension 可使已有错误的 Invocation 仍为 suspended；显式 Pause 可停在 paused。所有合法工作结算后按确认错误决定 failed。不得仅因无活跃 Task 丢弃合法逻辑工作。
- 区分真实 Node error、Edge error、Invocation 级调度错误、失败依赖传播、正常 Skip、策略取消、Retry 中间错误。失败依赖的 Join 不运行 Operator；同一失败不因传播产生重复 ErrorInfo。
- Node 的输入准备、实际执行、控制协议及 Node 自身 Hook 失败遵循对应归类；Condition 异常或结果契约失败归属实际 Edge，保持非 Retry，按 FailurePolicy 决定剩余出边评估与结算：fail_fast/continue_running_node 在首个失败后停止且不准入新 Node；continue_running_branch 继续评估并结算实际成功、正常不选与失败边，成功且依赖合法的后继继续。每条实际失败 Edge 独立记录确认错误，未评估和派生失败不生成伪错误。非法返回 Suspension 属契约失败，不进入 Retry。用户独立抛出的业务异常按 RetryPolicy 处理，不能只凭类名把所有 ContractError 改成不可重试。
- Core 产生的 RuntimeAPI 违规按非 Retry 的契约错误归类；用户捕获后正常返回仍按实际结果处理。Timeout 与错误归类遵循 §6.5，不根据异常类名一概禁止用户业务错误重试。其他未定义的错误优先级冲突须报告而非擅自修改。
- 无法解析的真正调度停滞为 WorkflowStalled（WORKFLOW_STALLED），保留先前真实错误；LoopControlError 为 Invocation 级调度错误，不走 Node FailurePolicy，终止并清理剩余工作；已经成功完成业务输出与 Binding 的 Node 不因后续路由或调度错误回退其完成事实。
- 无有效挂起/合法剩余工作、自然结束却无成功结构出口且无其他错误时，报告 WorkflowNoOutput；不得覆盖已有错误或将合法取消/暂停当成 NoOutput。
- 内核程序缺陷不是业务错误：关闭执行、发布 failed、必要清理后向 drive 及仍等待结果的已接受控制传播异常，不吞掉缺陷。Native cancellation 同样保留其传播语义。
- Cancel/失败/暂停相互作用遵循实际接受与提交顺序，保留真实已提交成果；失败策略决定剩余工作是否合法，而不是新增控制状态。

## 11. 原生业务数据、Context、所有权与类型元数据

### 11.1 数据与所有权

- 执行层传递原生 Python 对象，包括 Pydantic、TypedDict、容器、标准库类型或自定义对象；不限制业务类型、不递归校验、不自动转换、不强制序列化。资源由开发者/外部 Host 管理，Core 不承诺其持久化、恢复或资源生命周期。
- Invocation 初始 Input、初始 Context 及已接受 Response，InputMapping/Aggregation/Operator/Continuation 返回的业务值、Suspension request/output、每次 yield 的 Chunk、Reducer finish 结果及 UserEvent data，在提交/交付成功后归 Core 所有。提供者不得通过旧引用修改对象或共享可变子对象；可转交已由 Core 持有的只读值，无须复制。Context Patch 的新值适用同样规则。控制对象与业务数据区分。
- Operator 输入及 Continuation 参数、Hook 的 Context/Incoming/Input/Output/Chunk 等业务值、公开 Result/Request/Event 均为语义只读；直接共享原生对象，不防御性复制。需要可写数据由用户自行构造或复制。Reducer State 为每次 Attempt 局部可写状态，不得借其间接修改只读业务值。
- 固定 mapped input 指已经准备完成的逻辑业务值；Retry 复用该值而非重跑 InputMapping，合法执行不修改它。并行消费者可以安全共享。Core 不将自身可写的内部调度列表、槽位或活动 Context 顶层容器直接作为框架生成的稳定结构记录发布；保留必要结构复制，避免内部操作污染合法业务消费者。开发者主动传递 Live Context 视图或其他动态业务对象时，保留对象自身行为，不冻结、不递归扫描；需要稳定业务值由提供者显式构造。不得为了“零复制”删除框架结构隔离。
- 取消 Frozen Model/List/Map、自定义数据代理和通用 freeze/materialize 路径。结构性 frozen dataclass、tuple、MappingProxyType 等可用于真实框架结构，不用于递归包装普通业务值。

### 11.2 Live Context 与原子 Patch

- Invocation 独立持有原生 mapping 形式的 Live Context；读取当前已提交值，不为 Node/Attempt/Stream 保留历史 Context 版本。已取出的子对象不会自动变为新值；下一次通过 Live Context 查询才读取最新内容。所有 Hook 包括 OutputBinding 的 Context 均语义只读。
- OutputBinding 同步返回 Context Patch 或 None（无修改）。Patch 仅支持新增/替换顶层 key 的 set 及删除顶层 key 的 delete；嵌套编辑由用户构造新的业务值，不允许直接修改 Context 或其已发布子对象。提交前确认整个 Patch 的结构与执行协议；成功时在同一同步结算边界一次发布，失败时无任何 Patch 修改。公开 ContextPatch 使用 set: Mapping[str, Any] 与 delete: Iterable[str]；同 key 同时 set/delete 整体拒绝，删除不存在 key 幂等忽略，重复删除去重，None/空 Patch 不修改。OutputBound 只记录实际提交的修改。不扩展为通用路径操作 DSL。
- 取消递归 COW、可写代理与 Context 快照管理。Binding 与 Edge Condition 是不同的逻辑发布步骤：Binding 成功后 Condition 失败不回滚已提交 Patch 或已完成 Node。原子性不涵盖开发者违反只读契约的直接修改或外部副作用。
- Runtime Event OutputBound 记录实际提交的 Patch；InvocationCreated 等由 Core 构造的初始 Context 结构记录隔离会被 Core 原地修改的顶层容器，业务子值直接共享。开发者主动将 Live Context 作为业务值传递时，不额外复制或限制。Recovery 只要求当前 Context，不要求恢复旧版本。

### 11.3 数据驻存

- 数据寿命由真实消费者决定。上游值在映射/准备输入完成且无剩余消费者后释放；共享值在所有消费者释放后回收。
- 仅当 Retry、Aggregation、StreamContext 或其他确定消费者仍需要时保留原 Unit input。Map 输出保留至聚合/结果构造需要结束；Map 内部可释放槽位，但不得修改共享业务 list。悬挂只保存当前请求、必要 Segment Output 和未消费 Response、目标与必要进度，消费/替换/取消后尽早清理。
- 正常 Node 输出按下游/出口消费关系保留，关闭 Scope 不累积历史；不因调试或潜在需求持有无消费者中间数据。
- 累计出口输出、当前已提交 Context 与确认错误均为公开 Invocation 产物，不能为内存优化提前丢弃。终态释放不必要执行状态，保留最终产物；外部消费者持有的值寿命由其自身负责（DEC-041，已验收）。

### 11.4 执行与序列化分离

- 移除执行层 ValueContract 及绑定于它的校验、序列化和恢复接口；Operator 只保留必要调用协议与原始类型元数据（包括显式声明的迁移）。不保留旧/新双轨兼容层。UI Schema 由外部工具按需生成，不能生成时由外部降级。
- 正常执行不创建 TypeAdapter、不扫描 Pydantic schema、不要求 JSON 兼容、不校验已构造 Model，不检查 list/dict/Union 的业务类型或上下游兼容性。业务类型注解用于描述，不作为业务数据拦截或隐式转换依据。Entry 参数数量及 Handler 流式身份由调用协议确定；保留既有返回注解声明流的用法，独立解析相关注解，不因无关业务注解无法解析而误判执行协议。OperatorContract 保留当前显式声明约定（input=None 为零参，单参 None 类型用 type(None)，chunk=None 为非流式）。Hook 静态返回注解不作为 Condition/OutputBinding 的拒绝依据；Map 的 list 输入形状、Condition 实际返回 bool、Patch、Suspension 等执行协议仍需正确处理。
- Serialization/Deserialization 完全由外部负责。Core 仅生成原生公开 Event、Checkpoint，并负责将自身私有结构表达为公开结构及从合法 Checkpoint 重建 Runtime；不编码、注册、扫描或转换业务值，不提供 JSON、record 转换方法或编解码回调。详见 §12.2–12.4。

## 12. Observation 与 InvocationResult

```text
InvocationState
    status: InvocationStatus
    suspensions: Mapping[SuspensionID, SuspensionInfo]

InvocationResult
    invocation_id
    state: InvocationState
    outputs: exit node ID -> business output
    context: Mapping[str, Any]
    errors: confirmed ErrorInfo sequence
```

- invocation.result 是所有生命周期下的同步只读观察，不驱动执行。未终止时可为轻量 live view；run/pause/cancel/resume 的返回值是当时稳定边界的独立快照，不随之后运行改变。不能把两种观察语义混淆。
- SuspensionInfo 暴露 ID 和 request，而非内部 Segment Output。生命周期读取、访问 maintained suspension mapping 为 O(1)，ID 查找预期平均 O(1)；不在每次查询扫描全部节点、复制 RuntimeState 或急切物化全部大值。
- 业务值查询直接共享原生只读值，调用者负责遵守语义只读。稳定 Result 的结构性快照仍独立，Core 自身不得错误修改已经发布的业务值；开发者主动提供的动态对象保留其动态行为。枚举与编码自然随访问数据量增加。
- Outputs 始终为结构性出口 ID 映射（声明顺序），区分不存在与显式 None；Errors 为真实确认错误（确认/执行顺序），不包含 Retry 中间错误、派生失败、取消清理伪错误或内部缺陷的伪业务 ErrorInfo。
- Context 是默认公开产物（DEC-041，已实现并验收）：InvocationResult.context 始终返回 Mapping[str, Any]，无 Context 时为空 Mapping 而非 None，不新增 return_context 或投影配置。created 展示初始 Context；非终态 invocation.result 与 watch 读取当前已提交 Live Context；run/pause/resume 返回的非终态稳定边界 Result 隔离 Context 顶层 Mapping，业务子值原样共享；completed/failed/cancelled 均保留最终已提交 Context，包括初始未删除键与实际 Set/Delete 结果。失败的 Binding、被放弃工作或未提交更新不进入 Result；Condition 失败不回滚此前已提交 Patch。
- created 的出口与错误为空；running、pausing、cancelling、paused、suspended 均展示当前已提交的累计出口及错误和有效 unresolved requests；终态悬挂集合为空。completed 无确认错误；failed/cancelled 保留此前真实成果。
- Invocation 执行生命周期与对象/结果生命周期分开。终态释放 RuntimeState、无需求的 IR、挂起数据、调度执行资源和中间值，保留最终 Result、Context 及 ID；终态可直接移交现有 Context 顶层容器，无须复制或清空已发布映射。Result 持有 Context 可能延长业务对象寿命，这是默认返回完整产物的有意语义变化。已返回 Result 可由调用者独立持有且不引用完整 RuntimeState；Core 不保留完整历史或全局 registry/eviction 服务。Unload 后仍不可读取 invocation.result，已返回视图/快照由外部持有，Load 根据现有 Checkpoint 恢复新的当前观察，不将旧观察重绑定到新 RuntimeState。

### 12.1 Watch：公开 Observation 的变化通知

- watch() -> AsyncIterator[InvocationResult]，首次迭代立即返回当前 result，后续在公开 status、unresolved suspensions、outputs、context、errors 有有效变化时返回最新 result；没有变化则异步等待，不轮询。返回值与 result 查询具有相同 live-view/终态语义，不是各次通知的历史快照。
- 通知仅在相应逻辑变更完整提交后发布。包括生命周期准入及结算、合法 Suspension 登记、整批 Response 接受后的移除、取消/失败导致挂起失效、已提交结构出口、Context Patch 与确认错误。Context Patch 完整原子提交后，非空 set 或实际删除键可触发通知；None、空 Patch、仅删除不存在键不通知，不比较任意业务值的相等性来推断变化。允许与同一逻辑提交的其他通知合并，不执行外部回调、不新增让步或任务。不等待整个 Invocation 稳定；内部 Node/Unit/Attempt、Chunk、路由等未改变公开 Result 的操作不通知。拒绝控制、未返回的 Suspension、未确认的 Retry 错误不通知。
- 通知可合并；不保证每次变化均单独交付，不保留历史队列、Delta、回放游标或独立快照。不得丢失查询与等待之间的唤醒；慢观察者再次迭代应能读到最新变化。一次逻辑提交允许同时影响多个公开字段。
- 每个 watch() 独立；多个观察者可在同一执行 event loop 中并行等待。观察不绑定或夺取 drive 的所有权。paused/suspended（包括已接受全部 Response）仍可继续观察；终态返回最终 Result 后结束，已终态新订阅同样只返回最终 Result 后结束。
- 停止、关闭或取消观察只清理自身等待资源，不改变 Invocation、其他观察者或已接受的控制；发布不执行外部 callback、不等待消费者、不增加强制执行让步或后台执行任务。通知实际交付受 asyncio 协作调度限制，不承诺抢占同步 Handler。没有观察者时不积累通知或历史。
- Watch 独立于 Runtime Event/Trace/Recovery 和业务输出 Stream；不要求事件记录已启用，不承担历史数据传输或逐 Token 输出。内部唤醒机制和表示由实现决定，不新增公开通知类型、过滤参数或 Revision API。外部可以在 watch 消费过程中合法调用 Control API，但 watch 本身始终只读。

### 12.2 Runtime Event 与 Event Handler

Runtime Event 是可选执行日志，依附真实执行事实而非驱动执行。它与 Watch、User Event 和 Recovery 独立，不是 RuntimeState 的镜像或 State Operation。外部根据 Workflow 定义及日志投影 Graph/Trace，不要求记录每个内部状态。

- Invocation 独立接收可选同步 runtime_event_handler、user_event_handler（默认 None），以及 runtime_event_level（默认 standard）。对应 Handler 缺省即关闭采集；Level 仅有 Basic/Standard/Full，未绑定 Runtime Handler 时不生效；Basic 记录整体执行路径、关键错误及挂起/响应，Standard 增加实际 OperatorCall、自定义 Hook、内部时间，Full 在 Standard 基础上增加业务 Data。共享 Handler 合法，各 Invocation 独立序号与统计。
- Event 公共结构为 invocation_id、sequence、event_type、timestamp、timing、payload、data。没有独立 Event ID 或 Call ID。Occurrence、Scope、Unit index、Attempt、Segment、Handler 标识实际工作；不单独记录 Unit/Attempt/Segment 生命周期。payload 是非业务语义，data 仅 Full，直接表示相应业务对象。OutputBound 仅记录实际提交的 Context 修改，不保存完整 Context。
- 时间戳统一绝对时间；Timing 包含适用的 elapsed_ns、execution_ns、queue_ns、event_overhead_ns、backoff_ns。高精度单调时钟（perf_counter_ns）记录实际时间，真实零耗时合法，区分日志开销，不改变既有 Timeout/Retry 语义或引入生产虚拟时钟；当前 Event 尚未发生的交付成本不计入自己的统计。
- 记录 24 种 Event（Basic 17 种）。Invocation 独立生命周期事件；Node 仅实际开始、完成、失败、取消；不记录 Ready/Blocked/Skip、pausing/cancelling 或独立 Loop/Watch 生命周期。RoutingResolved 合并一次路由的真实判断及提交事实，EdgeFailed/SchedulerFailed 独立真实错误。OperatorCallSuspended 合并调用结束与登记，SuspensionResponded 对原子接受批次只记一次。自定义 Hook 单条结果；默认聚合和逐 Stream Chunk 不记录。
- 在采集前判断 Level，每条 Event 生成后立即同步交付，无 Core 缓存、异步 worker、ACK 或 retry。普通 Event Handler 异常隔离并尽力独立报告，继续执行与后续交付；不将其归为业务失败。同步 Event Handler 可以阻塞真实执行。存储及缓冲由外部负责。
- Event 构造时完成 Core 私有结构的必要转换；公开 RuntimeEvent、RuntimeEventTiming、ErrorInfo 等公开类型可直接交付，业务 data 原生引用保持不变。缺失 data 与显式 None 必须可由公开契约区分，不要求消费者处理私有哨兵。直接交付 Event 对象，不提供 to_json/from_json、to_record/from_record 或额外 Record 层。需要稳定历史内容的外部 Handler 在同步接收时编码或自行隔离，再缓冲/异步写入；延迟处理由外部负责。不保留历史、不延长正常业务驻存。Off 不创建日志专用状态/对象或读取日志时钟；Basic 不为普通 Map Unit 逐一记录。执行、控制、失败、数据所有权契约不因日志改变。

完整清单、记录位置、字段见历史 [Phase 4.2](requirements/PHASE4.2.md)。DEC-038 删除 EventSink 与 LoggingEventSink；提供可直接绑定的同步 log_runtime_event、log_user_event 函数，保留标准 logging、日志级别/Logger 可配置能力与 structured extra 中原生 Event；不默认绑定。具体接口与验收见 [Core External Interface Simplification](requirements/CORE-EXTERNAL-INTERFACE.md)。

### 12.3 User Event

User Event 独立于 Runtime Event、Watch、Recovery。Node 通过不可变 UserEvents 配置对象按六个具名字段绑定统一类型的 UserEventMapper，不在 Operator、StreamReducer 或其他 Hook 中主动 emit。在 V2 的映射基础上支持每个成功 Call 的输出。Mapper 仅获得当前输出/结果及实际执行身份，不获得原始 Input 或完整 Invocation Context，不保留历史业务数据。无 User Event Handler 或对应 Mapper 跳过。Spec 的 persist 仅声明是否允许保存该事件，存储策略由外部决定。同步重入 respond 时 User Event 可能先生成 responded 后生成 suspended；保留实际生成及即时交付，不承诺同一 Suspension 的额外因果排序，不增设通知队列。同步映射与交付、触发边界及异常隔离见 [Phase 4.3](requirements/PHASE4.3.md)。UserEvents 类型化配置继续有效；独立 user_event_handler 接收原生 UserEvent，两类 Recorder 和序号仍独立。

**User Event 契约（DEC-037、DEC-043）**：UserEvent 包含 invocation_id、sequence、timestamp（Unix epoch 微秒）、type、data、persist。UserEventSpec 包含 type、data、persist。Core 自动提供前三项，业务类型和数据完全由 Mapper 决定，不附加 phase、node_id、scope、Unit/Attempt/Segment、Handler 或 Suspension 等来源字段，也不增设来源容器。UserEventContext 保留现有完整能力，开发者按需将来源信息写入 data。保留六种触发位置、同步交付、独立序号、原生对象语义、异常隔离及恢复行为。不提供 Core 编解码或 Record 转换方法，外部按需消费原生 Event。详见 [User Event Simplification](requirements/USER-EVENT-SIMPLIFICATION.md)。字段扩展以 [逐事件持久化开关](requirements/USER-EVENT-PERSISTENCE.md) 为准（DEC-043，已验收）。

Mapper 可逐条声明 `persist: bool = True`。False 仍正常编号并实时交付，Host 跳过该条 UserEvent 的历史保存。True 允许消费方按配置保存。Core 不执行持久化。Mapper 返回 None 仍表示不产生事件。

### 12.4 Checkpoint 与 Load/Unload（DEC-031、DEC-038）

Checkpoint 用于外部显式保存、卸载与重新加载尚未完成的 Invocation，不是自动故障恢复系统。Core 不管理 Checkpoint 存储、自动周期、任务接管、历史记录或外部副作用；Runtime Event、User Event、Watch 继续独立。

**原生 Checkpoint 与外部序列化**

- checkpoint() 直接返回原生结构化 dict，包含独立结构版本（不是外部 wire format 或 Workflow Version）。Core 负责转换自身私有状态、内部哨兵、复合索引等，不暴露 RuntimeState 或私有运行对象；业务值原样传递。无业务值编码、类型注册、可序列化检查、深拷贝或专门为延迟消费引入引用隔离；必要结构转换不等于复制业务数据。保留 UNSET/None、未完成 Map 槽位/已完成 None 等语义，不与任意业务值冲突。
- Checkpoint 为稳定边界的原生状态提取结果，不承诺物理隔离或长期不可变。外部若需要稳定持久化记录，应在继续执行或修改引用前同步完成序列化；延迟消费、复用、Fork 式共享业务对象的隔离由外部负责。Core 不保留额外 Checkpoint 副本。
- Core 不提供 Codec、序列化协议、编解码回调、JSON/Record 方法或格式兼容层。外部独立完成序列化/反序列化，恢复时将原生结构交给 Core 校验与重建。不承诺旧 JSON 迁移；无效结构或恢复失败不得发布部分加载状态。

**Checkpoint、Unload、Load**

- 三个独立的显式操作：checkpoint 提取原生 Checkpoint，不 Pause、不 Unload；unload 释放全部运行状态，不创建/缓存 Checkpoint、不 Cancel；load 从外部提供的 Checkpoint 重建状态，不自动 drive。均为同步控制/管理能力，不新增 Runtime Event 或 User Event。具体 API 形状见本轮维护需求，命名之外的内部布局由实现决定。
- 仅允许在已完整结算的 created、paused、suspended 稳定边界创建 Checkpoint 或 Unload。Running/pausing/cancelling 及终态不支持；已有 Segment 级 Pause、响应接受及自然结算不变。不存在活跃 Handler/Hook/结算或正在发布的未完成边界；同步 Event Handler/Mapper 重入不能导出不一致状态。外部先调用已有 Pause 等控制取得稳定边界，Core 不为 Checkpoint 改变调度。
- checkpoint/load 的同步结构提取或重建期间禁止同一目标 Invocation 接受新的执行控制、响应和状态管理操作（含递归 checkpoint/load）；在修改或交付前以 InvocationControlError 拒绝，成功/失败均释放临时管理标识。仅实际准入才算接受 async 控制；允许合法只读查询与其他 Invocation 的操作。外部 Event 消费和已有 Event Handler/Mapper 合法重入不受额外限制；不为用户业务对象修改或外部副作用提供事务回滚。
- Invocation 是外部持有的对象，不等同 RuntimeState。Unload 解除 Core 对全部运行数据、Observation、Recorder、调度、业务值和物理资源的持有；仅允许保留身份及必要非运行配置，不持有替代 RuntimeState、完整 Result 或 Checkpoint。卸载不终止逻辑 Invocation，不改变 ID，不要求先保存，外部负责持久化、引用与生命周期。终态继续自动释放执行状态，按 DEC-041 保留最终 Result（含 Context），不创建终态 Checkpoint。
- Load 支持原有已卸载对象恢复，以及外部在新进程由 Checkpoint 创建 Invocation。恢复原 Invocation ID、Suspension ID、保存时生命周期及精确逻辑进度，不调用已结算用户代码、不重新初始化已开始的调度、不产生创建/加载/卸载/Checkpoint 事件。Workflow/IR、两个 Event Handler、Runtime Event Level 与 bindings 由外部提供/绑定；不恢复旧 event loop 或物理资源。驻存期间既有 owner 约束不变；卸载后重新绑定执行环境。外部负责避免相同逻辑身份的并行驱动与历史冲突。
- Checkpoint 保存 Workflow ID 和开发者声明的 Version；加载仅进行 ID/Version 匹配及必要格式、结构/引用一致性校验，不引入 Workflow Revision、Graph Fingerprint、代码哈希、自动迁移或兼容性推断。

**最小可恢复逻辑状态**

保存整个 Invocation 在稳定边界的必要逻辑状态：身份、入口与状态、尚需使用的 Input/Context/Output、固定 mapped input、Map 已完成结果和剩余进度、Unit/Attempt/Segment 与挂起/待消费续体响应、Retry 次序和预算、Occurrence/Scope/Ready/Runnable/Resolution/Boundary 及不能从剩余事实推导的 Loop/失败标记、累计公开 Outputs/Errors。保留有意义的顺序及 UNSET/None 等区别。只保留必要业务值；可无损重建的消费者计数、调度索引和 Scope 派生计数在加载时重建，不重跑用户代码。不保存 Workflow 定义/IR、bindings、Task/Coroutine/Future/Lock/Timer、Watch waiter、Event Handler 或外部 Codec、用户函数、已释放业务数据、事件历史或临时 Chunk/Reducer。RuntimeState 是唯一 live 状态，不维护镜像。

**Event 配置与时间连续性**

- Load 允许重新绑定独立 Event Handler 与 Runtime Event Level，Handler 缺省关闭对应采集。Occurrence/Unit/Attempt/Segment/Handler 属于真实执行身份，由逻辑进度提供，不依赖 Recorder；保存有效挂起的来源身份和续体进度，确保此前 Off 时多次挂起后仍能正确记录。两类 Event 独立 Sequence 保留已生成编号高水位（含交付失败），关闭时不推进、重新启用后延续。不补发历史或新增管理 Event。
- 恢复已采集的有效累计 Timing；历史依据缺失则相应字段为 None，不用局部时间伪造完整指标。新开始的工作按新配置记录。Off 不继续日志专用采集，不保留无用日志历史；必要逻辑身份和序号高水位不依赖日志是否开启。
- Checkpoint 至 Load 的经过时间计入 Invocation/Node elapsed_ns；queue_ns 只计入按现有准入语义已具备执行资格的等待（不含未响应挂起和未到期 Backoff）。不计入实际 Operator/Hook execution_ns、event_overhead_ns 或 Attempt Timeout。保留已累计时间与剩余预算，Retry Backoff 继续经过。
- 跨进程经过时间按 `max(0, load_wall_time - checkpoint_wall_time)` 估算，Retry 剩余等待扣除该间隔并截断到非负，再在当前执行环境重建单调时钟期限。Checkpoint 与 Unload 独立，起点为 Checkpoint 而非 Unload。墙钟回拨按零经过、前跳可能提前到期；不承诺时钟异常时精确，不引入时间同步服务或 ClockProvider。具体规则与验收见阶段需求。

**明确延后**：运行中 Checkpoint、统一 Commit Point/Commit Sequence、State Operation、StateCommitted、Hybrid、历史 Replay/Fork、自动持久化与自动故障恢复均不属于本阶段。旧 [Phase 4.4.0](requirements/PHASE4.4.0.md) 为独立历史实验；不预建其 Recorder、增量 Buffer、RecoverySink、CheckpointPolicy 或其他未来基础设施。详见 [Phase 4.4](requirements/PHASE4.4.md)。

## 13. 完整执行流程

1. 构造/编译 WorkflowIR；创建 Invocation，校验入口与创建协议，取得 Input/Context 所有权，状态 created。
2. 调用 run，接受 drive 并发布 running；Scheduler 根据入口及依赖生成 ready work。
3. Runtime 准入 Node/Unit/Attempt/Segment，InputMapping 及数据准备；Executor 执行 Entry 或 Continuation，应用 Retry/Timeout/Stream 等策略。
4. Segment 可能正常完成、失败、取消或返回 Suspension；Runtime 确认合法控制结果、保存逻辑进度、释放执行容量；其他合法工作继续。
5. Node 全部必需 Unit 成功后聚合、接受业务输出、提交 Binding Patch，确认 Node 完成；随后按既有路由策略评估 Conditions、结算 Edge 与调度结果。Node 完成不依赖后续路由成功；Scope 和消费者计数随真实工作推进，不重复结算或额外保留历史。
6. 外部通过 result/watch 观察已提交信息，可 Pause、Cancel、respond 或 resume；响应接受与 drive 可分离，所有执行仍经过唯一 drive 和控制规则。
7. 自然完成、失败、取消、显式暂停或自然挂起到达稳定边界；返回累计 InvocationResult，释放不再必要的执行资源。
8. 非终态可按矩阵继续 drive；终态保留产品、释放运行状态。外部可在 §12.4 所述非终态稳定边界显式创建 Checkpoint、Unload/Load；终态保留已提交 Outputs、Context 与 Errors，释放执行状态（DEC-041）。

## 14. 后续设计边界（尚非当前契约）

- 跨 Invocation 交互、Signal/Mailbox、Timer/Select 已确定由外部组合，不作为 Phase 3 Core 原语；未来 Web Prototype 可验证组合能力，外部架构、消息存储、关系与调度策略不在本阶段定义。
- Phase 4 后续：Event 和 [Core Simplification](requirements/PHASE4.3.2-4.3.6.md) 均已验收。Recovery 旧基线原型保持独立；正式 Phase 4.4 已在 core-simplification 实现并验收 稳定边界 Checkpoint、Unload/Load 与历史 JSON Serialization（当前接口由 DEC-038 替代）；运行中记录、State Operation、Replay/Fork 与自动容灾留待独立设计。旧 V2 的 Event/Delta/Recovery 方案不是默认新契约。
- Phase 5 仅保留静态 SubWorkflow。动态 Operator Resolver/Binding 暂缓，不预建动态解析接口、执行反馈、绑定状态及恢复设施；普通 Operator 内部的业务动态选择仍由开发者自行实现。Capability、Registry、Provider、负载均衡等不属于 Core。
- 静态 SubWorkflow 已实现并验收（§4.3、Phase 5、DEC-035）。Spawn/Await Workflow 仍由外部模块实现，不属于 SubWorkflow。
- SubWorkflow 已完成设计、实现、审查及负责人验收，Core 进入稳定维护阶段；本轮暂不补充 Examples；[Core Correctness Fix](requirements/CORE-CORRECTNESS-FIX.md) 已完成并验收，不重新开启功能开发；开发重点转入其他模块。State Operation、运行中 Checkpoint、Replay/Fork、自动故障恢复及节点级远程执行不作为收尾前提。必要回归、集成及性能验证纳入最终验收，不单独扩展架构。实际需求或缺陷可重新触发 Core 设计与修复。

以上是设计范围及方向，不是已实现能力或要求提前建设的内部抽象。详见 [ROADMAP.md](ROADMAP.md)。
