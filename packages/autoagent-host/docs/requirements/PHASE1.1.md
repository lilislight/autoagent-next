# Phase 1.1 — Workflow Registry（重写要求）

状态：首次实现未验收，负责人要求直接重写（2026-12-17）；重写及后续修复于 2026-12-18 正式验收通过，见 [正式验收记录](../reviews/PHASE1.1-ACCEPTANCE.md)。
开发分支：host；重写基线：`bb79d4f477af36246610db535d0b7fb6a1849443`。
依据：[DESIGN §7](../DESIGN.md#7-workflow-registry)、HD-006/007/008/009、根 AGENTS.md。
本文件替代[首次实现要求](https://github.com/lilislight/autoagent-next/blob/985241137a3895f10aff6bc619a3ffa50ed1d3f5/packages/autoagent-host/docs/requirements/PHASE1.1.md)的实现细节；[首次审查](../reviews/PHASE1.1-REVIEW.md)作为历史证据保留。重写不是对旧实现逐项补丁，不要求兼容未验收的 API、DTO、文件结构或仅验证旧实现细节的测试。已确认的功能语义必须保留。

## 1. 目标

仅实现独立、同步、进程内的 Workflow Registry，以及静态 Metadata 提取和查询。正常使用者可注册一个 Workflow，读取可执行 IR 直接构建 Core Invocation，读取描述以展示 Workflow 图、定义与入口输入提示。不实现完整 Host。

最小组织：Registry + Metadata 提取/查询 + 少量 Schema helper。文件组织可调整；不按功能表格逐项建立类。Registry 是必要管理对象，Metadata 优先使用普通 dict/list 与基本 JSON 值；可用少量有明确作用的类型标注或简单记录，不为每个字段/嵌套对象/查询视图定义 DTO。所有描述不保留 IR、Callable、原生 Python 类型或业务对象引用。

## 2. Registry

- 接受 Core Workflow 或 WorkflowIR；Workflow 交 Core Compiler 编译一次，WorkflowIR 原实例复用。Core 已负责图、Operator、Hook、类型协议等校验；不在 Host 重复校验已编译合法图。
- 唯一键为 (workflow_id, version)，直接采用 Core 身份。不同版本共存；同键重复注册报错；没有替换、注销、latest、Revision、Hash、SemVer、隐式注册子 Workflow 或代码加载。
- 注册先完成编译及描述提取，再一次发布条目；真正编译错误/注册错误正常抛出，不留半注册条目。可选描述不可获取不是注册失败。
- 用一个简单字典保存每个键对应的 IR 和一份 Metadata。支持初始化时或运行中新增。没有跨线程、锁、异步、Host 启停或并发调度。
- 最小能力：register(workflow)、get_ir(id, version)、list_registered()（当前版本列表/摘要）、get_metadata(id, version)。查找不存在的项明确报错即可；不需要同时提供 find/get/contains/is_registered/list_versions 等同义 API。register 返回共享 IR 或简单注册结果即可。公开接口命名可合理调整，不需要维持旧接口。

## 3. Metadata：唯一事实来源

注册时由实际编译 IR 投影静态描述，不执行 Operator、Hook、Continuation 或 Reducer，不读取源码，不重新分析 Graph。字段按下表提供；配置不存在时可为 None 或省略，无法提取的可选描述可为 None/Unknown。不要为不存在的配置创建空 DTO，不推测默认值或执行状态。

| 对象 | 必要描述 |
| --- | --- |
| Workflow | workflow_id、version、failure_policy、entry_node_ids、exit_node_ids、nodes、edges、loop_regions、groups |
| Node | 编译后 id、operator_id、entry handler 可读名称、is_async、stream_kind；contract（input/output/chunk 类型描述与可得 JSON Schema）；不同于前一阶段的 unit_output_type、output_type（表达 Stream reducer / Map aggregate 等真实差异） |
| Continuation | continuation 名称、参数类型描述、is_async、stream_kind；不生成参数 Schema |
| Hooks | InputMapping、OutputBinding、Map aggregate、Stream reducer 的可读名称或存在性；UserEvents 按已配置 phase 记录 mapper 名称或存在性 |
| Policies | Map max_concurrency、Retry max_attempts/backoff_seconds/retry_on 类型名、Timeout seconds |
| Edge | id、source、target、condition 可读名称或存在性、is_control_edge（IR.control_edges） |
| Loop | 直接读取 LoopRegionIR 的 id、header_node_id、node_ids、entry_edge_ids、back_edge_id、exit_edge_ids、parent_loop_region_id |
| Group | 直接读取 IR.groups 的 id、parent_group_id、label、workflow_id、workflow_version、node_ids |

Group ID 只作不透明身份；不解析 /，不重算成员，不自动注册子 Workflow。子 Workflow ID/version 仅为描述，保留合法标量；无法直接描述的值可用安全类型名或 Unknown，不新增身份限制。

普通节点相同阶段的输出无需重复描述；只在简单、可靠地知道相同类型时省略重复（不调用未知对象的比较方法证明等价）。不建设全局 Schema registry、引用去重、哈希或跨节点共享机制。Runtime 状态、执行输出、错误、计数、时间、Session、旧 Capability/Command/Resource/Signal/Recovery 等不属于 Metadata。是否 runnable 由当前 Registry 决定。

数据与 Core 可执行对象分离。使用普通 JSON 兼容数据；不要求物理不可变或在内部递归 freeze/thaw、MappingProxyType、FrozenList、复制及反复校验。将 Registry 持有的描述视为语义只读；如实现需要返回独立可修改视图，用简单拷贝即可，不新增通用所有权系统。不得为了保护 Metadata 而改变 Core 数据或限制原生类型。

## 4. 类型描述与 JSON Schema

用途仅为展示与输入提示，不是输入验证、业务对象编码或类型系统。

- 一个类型描述最多包含可读名称与可选 JSON Schema（例如 {"type": "TaskRequest", "schema": {...}}）。None（无输入）与 type(None)（单参 null）必须区分。未知注解可用原始安全字符串、类名或 Unknown；不要求完整复原 Python typing 表达式。不要对未知对象调用 repr/str、任意属性探测、手动展开别名或递归格式化类型。
- Schema 统一使用 Pydantic TypeAdapter(annotation).json_schema() 直接生成完整类型的 Schema；允许声明 Host 的直接 Pydantic 依赖并使用 uv 更新锁。不自行解析 Python typing，不实现 Schema 生成器、递归 fallback、局部 Schema 合并、$defs 重命名/重定位、Schema 清洗框架或自定义类型注册。
- 生成失败、无法解析前向引用/类型别名、非 JSON 兼容 Schema 等情况，只降级该可选描述为 None 或简单已知外层形状。可在该描述边界处理普通异常；不捕获 BaseException，不用宽泛异常处理掩盖真实编译、注册错误或任意 Metadata 实现缺陷。类型描述也必须可靠降级。
- 完整 Schema 直接保留生成器的结果及引用结构；不得通过提取子 Schema 后拼接而破坏根引用。Schema 输出应可用标准 JSON 序列化；不能安全表达则省略该 Schema，不尝试递归清洗。除支持的整体 Schema 外，不承诺未知类型的精细字段结构。
- 只为合同 input/output/chunk、实际不同的 unit/node output 与必要的入口形状提供 Schema；Hook、Continuation、错误类等只需要名称/类型描述。禁止给所有函数、参数和返回值重复生成 Schema。
- Pydantic 自定义 Schema Hook 是正常库行为，不承诺禁止其所有用户代码执行；不得主动运行 Workflow 的业务 Handler/Hook/Reducer、默认工厂或输入验证/转换来推断描述。

## 5. Entry Input Schema（必须区分实际入口语义）

对每个 IR.entry_node_ids 提供描述；单入口可以默认选中，多入口显式选择或返回全部。非入口不能作为运行入口描述。描述包含 entry_node_id、accepts_input、mode、可读类型和可选 JSON Schema，字段名可合理调整。

| 情况 | mode | Schema |
| --- | --- | --- |
| 零参 | none | None，不接收 input |
| 普通单参，无 Mapping | contract | 复用 Operator Input Schema；无法生成则 None |
| 单参 type(None) | contract | {"type":"null"} |
| Map，无 Mapping | map | 对整体 list[Operator Input] 调用 TypeAdapter；失败则 {"type":"array"} |
| 存在 InputMapping（含 Map） | unconstrained | None 或 {}，不猜测 invocation input |
| Any / 未知类型 | 按上述入口模式 | None 或可靠的外层形状 |

无 Mapping 的 Map 入口可在提取时生成独立的入口数组 Schema，因为它与单元合同是不同语义；不另外复制普通入口的合同 Schema。成功生成的复杂 Map Schema 应保留完整 $defs / $ref。无法生成时数组形状就足够，不尝试部分解析。普通未知 list/dict 等可保留直接可知的外层 array/object，但不推断内部字段。使用 Schema 不影响 Python 原生输入，禁止 JSON 到 Python 转换和校验。

## 6. 查询

除精确查找 IR、当前注册列表及完整 Metadata，支持轻量 Graph、指定 Node/Edge/Group 的 Definition 与入口描述查询。可以用少量 Registry 方法或 Metadata 的直接投影函数；不为每种组合提供 find/get/list 的全套接口。Graph 仅需身份、节点 id/operator_id/map 标识、边 id/source/target/condition/control 标识、入口/出口、Loop/Group 等绘图数据；不返回详细类型 Schema/Hook 配置。Definition 查询直接从同一 Metadata 读取，不维护第二份记录、索引或缓存。Entry 查询复用同一数据源；不需要重新调用 Schema 生成器。无需 UI、布局、分页、版本比较、数据库查询。

## 7. 非范围（禁止提前实现）

Codec、Storage（含临时接口/MemoryStorage/DatabaseStorage）、历史查询/跨重启冲突、Host 生命周期、Invocation/Task/Result、Event、Checkpoint、Recovery、线程、锁、后台任务、Server/CLI/UI/Agent、源码加载与部署、Core 修改、外部 JSON 输入转换/自定义 Schema 扩展、通用 DTO/Schema/序列化框架。未确定的历史及持久化契约留 Phase 1.6/2/4.1。

## 8. 验收

- Workflow 与 IR 注册、一次编译/IR 原实例复用、不同版本、重复报错、真正编译失败无残留、精确查找及直接 Core Invocation 执行。
- Metadata 覆盖第 3 节实际配置，包含 Map/Stream/Continuation/UserEvents/Loop/真实嵌套及裁剪 Group，Graph 轻量、Definition/Entry 同源；缺少配置不虚构字段。描述可直接 json.dumps(..., allow_nan=False)，不持有可执行对象或 Python 类型引用。
- 所有第 5 节入口场景；普通 Pydantic/dataclass 模型、嵌套/递归模型与 Map 的完整有效 Schema；未知类型、未解析 alias、递归 alias 与 opaque 类型组合、repr 抛异常的合法原生注解均不阻断注册与原生运行。失败时允许简单降级；不要求保留旧实现的部分 tuple 子 Schema、精细类型名称或非有限默认值清洗。不得生成断裂 $ref。
- 不主动调用业务函数推断 Schema；不在 Host 新增 Core 合法性限制。保持已有有效功能测试，可替换仅绑定未验收内部结构/DTO 的测试。
- 按 AGENTS.md 运行 Host 包测试、隔离测试、Workspace 测试、适用 Lint/Format/Build/Diff Check。报告实际命令、结果、限制，给出简洁使用示例和完整 Metadata/Graph/Entry 示例。保留首次实现报告，另写 docs/reports/REPORT-PHASE1.1-REWRITE.md。
- 在最新 host 上删除/替换首次未验收实现及其无用 API/测试；普通提交，不 reset/revert 其他分支或重写 Git 历史。不修改其他包或已确认设计文档；不得自行验收或合并 main。

最终标准：功能完整、代码直接、所有可选描述失败可安全降级。宁可少显示一个未知类型的 Schema，也不要为展示引入新的运行限制或类型处理框架。
