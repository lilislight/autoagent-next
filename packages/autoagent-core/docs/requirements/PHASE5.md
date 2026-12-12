# Phase 5 — Compile-time SubWorkflow

## 1. 目标、基线与范围

基于已验收的 `core-simplification`，源码验收提交 `de6b4dc6183189da7c2c3f6a552379a1bfb93e3a`，生产源码树 `7fec57128492bedb7adef97d837d7bbbc87944ca`。负责人确认沿用 V2 已有 SubWorkflow 设计，适配当前 Core 的 Native Data Model、静态 Compiler 与显式 Checkpoint 契约；这是最后一项计划内 Core 功能开发。

参考固定 V2 提交 `AutoAgent/main@a3e776207c0e676488ca5a00feb29d950860b45e`：

- [编译展开实现](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/compiler/expansion.py)
- [Workflow 定义与绑定](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/workflow/workflow.py) · [Node 定义](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/workflow/node.py)
- [IR 中的局部身份](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/compiler/workflow_ir.py)
- [编译测试](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/tests/test_compiler.py#L225-L454) · [执行与 Hook 测试](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/tests/test_workflow_executor.py#L190-L251)

只迁移有用的定义层组合语义，不直接移植 V2 Pydantic、Capability、Output Lookup、旧 Policy、Registry、Revision 或 Runtime。遵守 AGENTS.md、DESIGN §4.3、DEC-035 及已验收的其他契约。

**不实现：** 动态 Operator Resolver/Binding、运行中修改图、跨 Invocation Spawn/Await、独立 SubWorkflow Runtime/Context/FailurePolicy、子图级 Retry/Timeout/Map/Stream、入口出口虚拟执行节点、Session/Worker/持久化协调、State Operation、Replay/Fork、自动故障恢复。不得预建对应抽象。

## 2. 定义层 API

SubWorkflow 是直接引用一个 Workflow 对象的静态组合占位符，具有嵌入实例 ID 和可选的入口、出口选择。父 Workflow.nodes 支持普通 Node 与 SubWorkflow 混合定义。外部 Edge 仍用普通 ID 连接占位符，不需要新 Edge 类型。概念用法（字段及布局以最简实现为准，保留既有普通 Node/Workflow 构造兼容性）：

```python
child = Workflow(
    id="review",
    nodes=(prepare, review, summarize),
    edges=(Edge("prepared", "prepare", "review"), Edge("reviewed", "review", "summarize")),
)

parent = Workflow(
    id="main",
    nodes=(
        start,
        SubWorkflow(
            id="review_task",
            workflow=child,
            entry_node_id="prepare",
            exit_node_id="summarize",
        ),
        finish,
    ),
    edges=(
        Edge("enter", "start", "review_task"),
        Edge("leave", "review_task", "finish"),
    ),
)
```

- 单一有效边界可省略选择器。复用同一个 Workflow 不需要复制业务 Operator、Handler 或用户资源；每次嵌入拥有独立命名路径。支持递归嵌套与普通 Node/SubWorkflow 任意合法组合。
- 占位符不是 Operator 或真实 Node，不单独配置执行 Hook、UserEvents、Map、Stream、Retry、Timeout 或 FailurePolicy。需要这些行为由内部普通 Node 定义；不静默忽略声明的行为，不给子图隐式生成 Handler。
- 使用当前声明式定义方式，不引入 V2 mutable builder、自动生成 Edge ID、显式 entry marker 或额外 Registry。子 Workflow 的 ID/Version 不用于注册和运行身份，不单独执行或持久化。

## 3. 递归展开及边界

### 3.1 基本流程

Compiler 在普通节点编译、拓扑分析和循环分析之前，递归展开直接引用的子 Workflow；处理嵌入实例路径、选定边界及引用重写，再由现有普通编译流程生成唯一 WorkflowIR。不要在每次 Invocation 执行中展开或解释 SubWorkflow。

- 使用 V2 的 `/` 分隔确定性全局 Node/Edge ID，例如 `review_task/prepare`、`review_task/prepared`、`outer/inner/work`。路径基于嵌入实例 ID 而非子 Workflow 自身 ID；根层未嵌入 Node/Edge 保持原 ID。普通父边的 ID 保持其定义层路径，不因实际端点改写而变名。
- 对同一 Workflow 对象的不同嵌入分别展开，祖先引用链上的真实递归（直接或间接）报编译错误；不可把合法重复引用当递归。展开不修改原始 Workflow、Node、Edge 或业务对象，保持确定性的声明顺序。无需新的深拷贝、冻结或 Runtime Scope。
- 同层占位符与 Node ID 必须唯一；实际展开后的 Node/Edge ID 冲突及非法引用按现有编译协议处理。不能因字典覆盖、选择或展开而把应检查的冲突或可达非法边静默隐藏。不得仅因 ID 含 `/` 就禁止原本合法的普通 Workflow；检查实际碰撞即可。

### 3.2 入口选择与可达裁剪

继承 V2 的**单选边界**语义，不把占位符解释成自动向多个入口广播或等待多个出口。

- 入口/出口候选是结构性边界（不是任意内部节点）。选择器使用该子 Workflow 定义层的局部 Node ID；当边界为嵌套占位符时，递归解析它的对应选定边界。
- 结构性入口只有一个时默认选定；多个入口时要求明确选择；没有合法入口或选择不存在/不是结构入口的节点时明确编译错误。
- 选择入口后按有向图结构计算从该入口可达的范围，保留可达节点及其相关出边；不执行 Condition 或根据猜测的业务结果裁剪。排除其他入口的不可达路径，不强制执行全部原子图；来自已裁剪源的边不再影响保留节点的输入计数。可达源引用不存在的目标仍必须报错。
- 不因为无法独立证明子 Workflow 的所有分支终止、所有业务类型匹配或未选中路径行为而增加新禁令。最终保留图仍须符合现有调用、Join、Loop、拓扑及结构契约。

### 3.3 出口选择与父边重写

- 先选入口及裁剪，再从保留范围的可达结构性出口中选择对外连接出口。单个候选自动选定；多个候选需要显式选择；缺失或无效选择报编译错误。嵌套边界选择遵循 V2 的定义层边界映射。
- 所有指向占位符的父入边重写到选定入口；所有从占位符出发的父出边重写到选定出口。保留 Edge ID、Condition、声明顺序及真实连接语义，SubWorkflow→SubWorkflow 连接同理。正常引用方式是连接占位符，不新增任意内部端点选择 API 或额外可见性/访问控制机制；最终实际图的端点引用仍由现有编译器验证。
- **选择出口不裁剪其他可达出口，不建立隐式 Join，不保证该出口一定执行。** 其他可达出口继续作为真实普通节点保留；若最终图中仍是结构出口，其成果仍按完整图的真实出口 ID 对外发布。外部后继只按正常边及选边规则推进，不等待其他子图分支全部结束。
- 编译后由完整图重新确定 root entry/exit、Loop Region、Back Edge、Scope、控制边、Join 等，不复制子 Workflow 的独立调度索引或额外套一层失败策略。编译入口和公开结果使用最终普通节点的全局 ID，不为占位符另外创建别名结果或虚拟出口。

## 4. Hook 局部身份与业务数据

V2 保留 authoring-local ID 与 compiled global ID；当前 Core 只适配现有 Hook 需要的最小身份信息，不迁移全局 Output Lookup 或完整 `scope_node_ids`。

| 使用位置 | 标识语义 |
| --- | --- |
| InputMappingContext.incoming | 默认保留定义层 Edge ID；同一 Node 的结构入边局部 ID 重复时，该 Node 全部 incoming 键固定使用全局 ID |
| ConditionContext.source_node_id | Edge 作者所在 Workflow 的原始 source ID；父边从子图占位符出发时仍为占位符 ID |
| Scheduler、RuntimeState、ErrorInfo、RuntimeEvent、UserEvent 身份 | 编译后的真实全局 ID |
| Invocation 入口/出口、Result、Checkpoint | 编译后的真实全局 ID |

例如子图内部 `Edge("prepared", "prepare", "review")` 展开为 `review_task/prepared`，内部 mapper 仍读 `ctx.incoming["prepared"]`。父边 `Edge("leave", "review_task", "finish")` 的 Condition 仍看到 source_node_id 为 `review_task`；实际 Runtime 路由及日志标识为 `review_task/summarize`。进入子图的父边保留父定义中的 Edge ID，入口 mapper 按真实选中输入消费它。不要把全局 ID 暴露给依赖原定义局部 ID 的 Hook，也不要把局部 ID 用作全局执行/恢复主键。

可在编译阶段生成最小必要映射或 Hook adapter，复用当前执行路径；不要求特定 IR 字段布局、包装层或所有 Hook 持有完整路径映射。负责人确认的补充契约：编译期对每个 Node 的全部结构入边检查作者局部 Edge ID。若任意两条重复，该 Node 的整个 incoming 统一采用编译后的全局 Edge ID，包括本身不冲突的边；即使运行时只有部分边激活也不切换。无冲突时继续使用局部 ID。不拒绝合法 Join、不覆盖数据、不添加重复别名或新增 RuntimeState。普通未嵌入 Workflow 的 Hook 行为和标识不变。

业务输入仍遵循现有 Core 契约：真正的 Invocation input 只提供给实际 root entry，嵌入入口通过正常父边获得上游结果；不把它自动转换成新的 invocation_input、不伪造子 Invocation 输入。原本独立 Workflow 的 mapper 如果只依赖 invocation_input，嵌入时应按正常 incoming/输入构造协议编写。默认单数据边直接传值，零参数控制边、显式 InputMapping、Join 规则保持不变，不额外封装输入输出或做业务类型转换。

所有节点共享一个 Live Context、一个 Invocation、一个 RuntimeState；不自动命名空间化 Context Key，不隐藏或复制业务值。OutputBinding/Condition 顺序、Patch 原子性及数据所有权不变。内部 Map/Stream/Retry/Timeout、Suspension/Continuation、UserEvents 等均是现有普通 Node 能力；最外层 Workflow 的 FailurePolicy 作用于展开后的全图。SubWorkflow 不构成调度 Scope 或管理/持久化边界。

## 5. 执行、观察与恢复兼容性

- 展开后 IR 只含现有普通 Node/Edge，Scheduler/Executor 不需要新的执行类型或子图生命周期；允许必要的最小 Hook 局部标识适配。没有 SubWorkflowStarted/Completed 等新 Event；现有两类 Event 的级别、顺序、Scope、Unit/Attempt/Segment、数据所有权及序列化语义保持。
- 同一个已编译 IR 可共享多个独立 Invocation；复用子图实例的业务状态仍按现有 Node/Occurrence/Unit 规则隔离，Live Context 有意共享于同一 Invocation。已消费的中间业务对象及时释放，不为图层级 UI 或 Hook 保留历史输出。
- Checkpoint 使用外层 Workflow ID + Version 与稳定展开后的真实标识，保留现有格式及最小逻辑状态；不新增子图状态、子版本表、图指纹或自动迁移。相同定义重新编译产生相同标识/拓扑，可按现有 API Load；开发者负责影响兼容性的定义变化及外层 Version。保留 Created/Paused/Suspended 边界、原对象及跨进程恢复、Event 序号与 Timing 语义。
- 默认未嵌入图的编译和执行协议不变，普通快路径不增加无用的运行时对象、历史数据、编码、日志采集或重复解析。保持零第三方运行时依赖。

## 6. 验收测试

以 V2 对应测试为语义参考，使用当前 Core API 重新构造用例，不直接复制依赖旧 Runtime/Output Lookup 的测试。保留既有测试。

| 范围 | 必须验证的代表场景 |
| --- | --- |
| 基本展开 | 单入口出口默认；父入/出边重写；普通 Node、嵌套及首尾为占位符；展开顺序和真实 root entry/exit |
| 复用与身份 | 同一子图复用两次、嵌套多层、同一 IR 多 Invocation；确定性路径、原定义不修改、Operator/业务资源不复制 |
| 边界选择 | 多入口须选择；选择后裁剪不可达路径；多可达出口须选择；无效/非结构/不可达选择报错；其他可达出口保留、可返回结果，父后继无隐式聚合或强制终止 |
| 非法定义 | 直接/间接递归；局部与展开 ID 冲突；可达非法端点不被裁剪隐藏；不支持占位符执行策略；最终图遵守现有编译协议，不新增无依据的限制 |
| Hook 与数据 | 子内部 incoming 局部 Edge ID、父边 Condition 占位符源 ID、嵌套 Hook 标识、父入边及真实 Invocation input；共享 Context/Patch、原生值、控制边和 Join；无历史输出查找 |
| 正常执行组合 | 与手工展开的普通图对照，包含分支、多出口、内部及跨边界合法 Loop/Join、Map/Stream、Retry/Timeout、失败策略；已完成行为及数据释放一致 |
| 控制与持久化 | 子图内部多次挂起/响应、Pause、Checkpoint/Unload/Load，等价重新编译及跨进程代表验证；恢复前后真实 ID、进度、结果、Event Sequence/Timing 不变，不重做已完成 Segment |
| 观察 | Runtime Event 各级别/Off、UserEvent、ErrorInfo、Result、JSON 往返使用真实全局 ID；无占位符伪事件或额外状态 |
| 兼容与性能 | 现有普通 Workflow API、合法输入和所有回归；无新增依赖、无明显热路径或驻存退化 |

以编译前后的真实业务结果、执行日志、错误和公开身份验证，不要求为测试构造新的内部状态体系。涉及现有协议未明确的新边界时先报告具体问题与最小方案，不擅自改变已验收语义。

## 7. 实现及交付

- 在 `core-simplification` 实现，严格遵循 AGENTS.md；Coding Agent 不得修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews。提供简单示例及中文实现/验证报告（建议 `docs/reports/REPORT-PHASE5.md`）。
- 执行新增定向测试、Core 全量、workspace、隔离 Core（含/不含可选 Pydantic）、lint、相关 format、diff check、sdist/wheel 构建；RuntimeWarning 按现有严格方式验证。保留历史格式提示与实际未执行事项。
- 对编译及执行改动进行与 Phase 4.4 验收基线相同环境、同负载的代表性能验证；区分编译开销和已编译 IR 执行开销。核对结果/Event 一致性、内存释放；若触及热路径，复用既有普通执行基准及必要驻存验证，必要时补充同规模手工展开与子图展开对照。原始数据和脚本归档于 owning package 的 benchmark 目录；不要求与本功能无关的旧恢复原型实验。性能结果不得替代功能正确性。
- 提交、push 并提供源码树/提交、测试命令与真实结果、变更范围和已知限制；停在 Review，负责人确认后才验收。完成 Phase 5 后 Core 暂时进入稳定维护，开发转向其他模块；不自动开启延期功能，不自行合并或删除分支。
