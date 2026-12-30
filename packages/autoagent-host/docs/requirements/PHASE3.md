# Phase 3 — Record、Codec 与独立 Storage

2026-12-30 · `host` · 设计已确认，尚未实施。依据 [DESIGN §3](../DESIGN.md#3-storage-与-events) 和 [HD-014 / HD-015](../DECISIONS.md)。按 3.1、3.2、3.3 顺序交付，每步独立验证。

本阶段交付可独立使用的数据层。调用方显式编码、构造记录、读写 Storage，需要时主动解码。保持 Phase 2 Host 的构造、执行、查询和关闭行为，禁止为了演示全流程提前接入自动持久化。无需改动 Core 或 Agent。

## 1. Phase 3.1 — 数据模型、StorageOptions 与 Codec

### 1.1 五类 Record

Record 是 Storage 读写的统一数据模型，独立于 ORM。复用已有公开类型与 Metadata 投影，避免重复定义运行时模型。业务载荷保存为可经 JSON 往返的编码数据。历史查看无需导入业务类。

| 记录 | 身份及内容 | 列表读取 |
| --- | --- | --- |
| WorkflowRecord | 每个 `(workflow_id, version)` 一份静态 Metadata，保留图、分组、定义与入口描述 | WorkflowSummary |
| InvocationRecord | 每个 `invocation_id` 一条，关联 Workflow ID 和版本，合并基本信息、时间、最近稳定状态、公开挂起请求、Errors 与选存的 Input、Outputs、Context | InvocationSummary |
| CheckpointRecord | 独立 `checkpoint_id`，关联 Invocation 和 Workflow 版本，包含保存时间与严格编码的完整快照。同一 Invocation 可有多份 | CheckpointSummary |
| RuntimeEventRecord | Invocation 内 Runtime 通道的原始 sequence、timestamp、event_type、timing、payload、has_data/data | 按序读取记录 |
| UserEventRecord | Invocation 内 User 通道的原始 sequence、timestamp、type、data，遵循 Core 的 persist 声明 | 按序读取记录 |

摘要不加载完整图、业务载荷或快照正文。区分未保存、实际值为 `None` 和更新时未提供的字段，保留 Core 对缺失 Input 和事件 data 的表达。WorkflowIR、Task、bindings 不入库。Session 和 Conversation 由上层管理。

### 1.2 保存选项

仅定义 Invocation 粒度的 StorageOptions。后续由创建 Invocation 的调用方指定，不提供 Host 级覆盖。启用存储即保存 Workflow Metadata、Invocation 基本信息与 Errors。

| 字段 | 默认值 |
| --- | --- |
| `save_input` | `True` |
| `save_outputs` | `True` |
| `save_context` | `False` |
| `save_runtime_events` | `True` |
| `save_user_events` | `True` |

保存范围只约束对应历史字段。原生结果、Checkpoint 和其他事件不会因此裁剪。例如关闭 Context 历史保存后，Checkpoint 仍包含恢复所需的 Context。Core 的 `runtime_event_level` 保持独立。UserEvent 要同时满足 `save_user_events` 和 `event.persist`，未来事件管线在历史编码与入队前过滤，保留实时交付及原始序号，允许有空洞。本期不接入 Handler。

### 1.3 一个同步 Codec

| 方法 | 语义 |
| --- | --- |
| `encode(value, *, strict=False)` | 同步捕获当前值，返回独立的 JSON 兼容编码数据，可包含类型和引用信息 |
| `decode(value, as_type=None)` | 有类型信息时可自动恢复，也可传目标类型解码普通 JSON。两者冲突明确报错。两者均无时保留基础数据 |
| `json_view(value)` | 将编码数据投影为普通展示 JSON，无须业务类，不执行对象恢复 |

- 默认实现覆盖基础 JSON 类型、常用容器、复合字典键、tuple、set、frozenset、时间类型、UUID、Decimal、Path、Enum、常用 Pydantic 模型、dataclass 和公开 Core 快照所需类型。保留 tuple 键及容器类型，避免把业务字典中同名字段误作编码标识。
- 自定义对象可提供 `to_dict()` 与类级 `from_dict(data)`，递归处理嵌套值。记录可定位的类型信息，无须逐类手动注册。仅有导出能力时允许生成历史视图，严格编码须有可靠恢复方式。允许替换 Codec，不内置 Pickle，也不兜底遍历任意对象的私有属性。
- 仅对可信来源且允许加载的应用类型执行自动恢复。历史读取和展示不得根据载荷任意导入模块或执行构造逻辑。类型缺失、冲突或不可恢复时显式解码给出可定位错误。具体标记格式与可信类型解析实现留给 3.1，须说明信任边界。
- 普通编码遇到不支持的值仅在该位置保留可识别的降级信息，保留其他字段。降级后的数据不承诺无损还原。
- Checkpoint 使用 `strict=True`，以整份快照为一次编码范围。保持支持类型的共享引用，包括跨 Context 和挂起数据的同一可变对象。无法可靠还原时报告路径及类型，禁止静默复制为独立对象或写出降级快照。首版无需支持循环引用，遇到不支持的环须明确失败。自定义方法内部丢失的语义由其作者负责。不同时间的独立编码不得共用可变快照。

**3.1 验收**：验证五类记录与默认值、真实空值和缺失、复合键、嵌套对象、自动及指定类型解码、类型冲突、标记碰撞、普通降级与严格失败。编码后修改原值不影响历史。展示路径在业务类不可用时仍能读取，且不执行恢复方法。

## 2. Phase 3.2 — Storage API 与 MemoryStorage

在 Host 包内提供可独立使用的异步 Storage 协议，首个实现为 MemoryStorage。仅提供以下 14 个业务方法。表中列表方法除首个必需的 invocation_id 外，过滤条件和分页参数均为关键字参数。

| 方法 | 返回 |
| --- | --- |
| `save_workflow(record)` | None |
| `get_workflow(workflow_id, version)` | WorkflowRecord 或 None |
| `list_workflows(*, workflow_id=None, limit=50, cursor=None)` | Page[WorkflowSummary] |
| `create_invocation(record)` | None |
| `update_invocation(invocation_id, update)` | None |
| `get_invocation(invocation_id)` | InvocationRecord 或 None |
| `list_invocations(*, workflow_id=None, status=None, limit=50, cursor=None)` | Page[InvocationSummary] |
| `save_checkpoint(record)` | None |
| `get_checkpoint(checkpoint_id)` | CheckpointRecord 或 None |
| `list_checkpoints(invocation_id, *, limit=50, cursor=None)` | Page[CheckpointSummary] |
| `append_runtime_events(events)` | None |
| `list_runtime_events(invocation_id, *, after_sequence=None, before_sequence=None, limit=100)` | list[RuntimeEventRecord] |
| `append_user_events(events)` | None |
| `list_user_events(invocation_id, *, after_sequence=None, before_sequence=None, limit=100)` | list[UserEventRecord] |

### 2.1 读写语义

- 写入与查询均隔离嵌套数据。写入成功后修改源对象或读取副本，不得改变后续读取。MemoryStorage 无须将编码记录再转为 JSON 字符串。显式解码由调用方完成。
- `InvocationUpdate` 只更新传入字段，允许在可空字段显式写入 `None`，也允许清空旧挂起列表。更新状态无需重复传入 Input。Storage 不驱动 Workflow，也不复制 Core 状态机。
- 单个写方法具有原子性，含一次追加的整批同类事件。写入失败向调用方报错，不留下部分更新或半批事件。不提供跨方法事务。
- 普通列表返回 `Page(items, next_cursor)`，末页无下一游标。使用稳定排序和唯一身份打破并列，游标标记上一页末项的位置。同一过滤条件下向前插入新项不应使已返回记录重复。无需 offset、总数或自定义排序。
- 两种事件分别批量追加、分别按各自 sequence 查询，不引入全局序号。after 和 before 均为开区间，允许跳号。向后续读从下界之后取，向前翻页取上界之前最近的一批，页内按序号递增。无混合事件查询。

**3.2 验收**：建立可供后续 DatabaseStorage 复用的 Storage 契约测试。覆盖 14 个方法、缺失查询、版本隔离、过滤、轻量列表、并列排序及插入后翻页、部分更新、读写隔离、多快照共存、双通道相同序号及空洞、双向范围查询、批量写入失败原子性。无需 Host 实例或数据库。

## 3. Phase 3.3 — 契约与真实数据验证

1. 用真实 Core Workflow 获取原生 Checkpoint，严格编码，经 JSON 往返、MemoryStorage 保存与读取后解码，交给匹配的 Core `Invocation.from_checkpoint`，按需显式传入新 bindings，恢复并比较结果。直接调用 Core 验证数据可用性，不新增 Host 驱动方法。
2. 构造 Context.history 与挂起输出共享列表的场景。恢复后在 continuation 中追加值，断言结果与 Context 同驻留执行一致。另测关闭历史 Context 后快照仍完整，以及不可恢复的值不会生成有效快照。
3. 使用真实 Agent 模型和本地构造的嵌套消息、工具结果等验证编码、展示和恢复。按仓库规范将跨包测试放在根 tests/，不引入 Host 对 Agent 的运行时依赖，不调用外部服务。
4. 复跑 Host 回归与可复用契约测试，报告覆盖范围、失败及未验证限制。保留现有 Phase 2 行为与测试。

## 4. 后续集成边界（不在本期实施）

- 后续默认使用 MemoryStorage，显式 `Host(storage=None)` 保持纯运行路径。Host 只查询驻留原生状态、结果与 watch，Storage 只查询历史，上层 Server 按需组合。终态先驻留至 Host 关闭。
- Invocation 在 created、paused、suspended、completed、failed、cancelled 稳定边界更新同一条历史，运行中的实时状态由 Core 与事件提供。公开挂起信息随记录保存，暂停或挂起不自动生成 Checkpoint。手动保存与卸载前保存分别由后续生命周期设计接入。
- 注册或创建的必要写入失败应报告操作失败。执行结果或事件保存失败独立报告，保留真实业务结果。手动快照失败报错，卸载前保存失败保留驻留实例。错误通知方式、并发控制、旧快照与已有历史的冲突处理另行设计。
- 不实现 Host 自动写入、Registry 自动同步、checkpoint/unload/load、终态释放、Fork、Rerun、删除或清理、跨方法事务、DatabaseStorage、实时订阅或后台写入管线。大对象、二进制及 Artifact 策略暂缓。
