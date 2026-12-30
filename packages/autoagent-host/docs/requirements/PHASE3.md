# Phase 3 — Record、Codec 与独立 Storage

2026-12-30 · `host` · 设计已确认，二次审查待[专项修复与复验](../reviews/PHASE3-REVIEW-R2.md)。依据 [DESIGN §3](../DESIGN.md#3-storage-与-events) 和 [HD-014 / HD-015 / HD-016 / HD-017](../DECISIONS.md)。按 3.1、3.2、3.3 顺序交付，每步独立验证。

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

**字段语义**。对适用字段区分关闭保存（`NOT_SAVED`）、原值缺失（如 Core 未传 Input 的 `UNSET`）、显式 `None` 和实际值。名称仅示意，可用等价的存在性标记，不能与用户同名字符串或字典碰撞。更新时未提供字段表示保持原值，独立于这四种记录状态。查询往返后仍须可区分。

公开挂起信息与 Errors 中的业务值也通过 `encode(..., strict=False)` 处理。无法序列化的审批 request 或错误详情只降级对应值，保留挂起身份、错误基本信息及其他可读内容。此规则不放宽 Checkpoint 的严格要求。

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
- 自动解码仅用于可信来源。默认除内置支持类型外，只在应用已加载且允许恢复的类型中解析。仅存在于 `sys.modules` 不代表可信。可显式配置可信模块范围，只有获准的模块才可按需加载，前缀匹配须遵守模块分段边界。禁止直接按载荷中的任意路径导入模块或调用任意属性。须说明默认准入规则及配置方式，无须逐类注册。
- 显式传入 `as_type` 时直接使用调用方提供的类型，不能先按载荷导入目标类。嵌套自动恢复同样遵循信任边界。严格编码时，对当前已知不可定位且无其他可靠恢复方式的类型（如函数内局部类）立即报错。保存后代码移动、类型消失或恢复环境拒绝加载时，解码明确报错并指出位置。
- `json_view` 展开非循环共享引用，不暴露内部引用标记。不得导入业务模块或调用恢复方法。对过深结构或过度展开提供保护，并说明触发后的表现。
- 普通编码遇到不支持的值仅在该位置保留可识别的降级信息，保留其他字段。降级后的数据不承诺无损还原。
- Checkpoint 使用 `strict=True`，以整份快照为一次编码范围。保持支持类型的共享引用，包括跨 Context 和挂起数据的同一可变对象。无法可靠还原时报告路径及类型，禁止静默复制为独立对象或写出降级快照。首版无需支持循环引用，遇到不支持的环须明确失败。自定义方法内部丢失的语义由其作者负责。不同时间的独立编码不得共用可变快照。
- Pydantic 的导出和重新校验都可能复制容器。编码时从原字段读取引用后递归处理，解码时验证共享关系，不能只比较内容或无条件跳过模型校验。以编码前实际存在的引用关系为准。
- 普通 JSON 指定类型时按业务规则构造。恢复已编码的模型快照时使用内部字段名和保存的实际值，保持字段设置状态、精度与共享关系。保留必要的可信类型、结构与声明式约束检查，不将校验转换结果写回，不重新解释输入别名或重复触发业务初始化。复验覆盖 [P1-02 三组回归](../reviews/PHASE3-REVIEW-R2.md)。

**3.1 验收**：验证五类记录与默认值、真实空值和缺失、复合键、嵌套对象、自动及指定类型解码、类型冲突、标记碰撞、普通降级与严格失败。编码后修改原值不影响历史。展示路径在业务类不可用时仍能读取，且不执行恢复方法。 测试默认拒绝未经允许的类型、可信模块配置、显式目标类型、不可定位类型、引用展开及保护。用两个字段实际共享同一列表的 Pydantic 模型，经严格编码、JSON 往返与解码检查 `is` 及修改可见性。无法可靠恢复的结构必须明确报错。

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

### 2.2 身份、冲突与关联

| 操作 | 预期行为 |
| --- | --- |
| `save_workflow` | 同 ID 和版本的静态 Metadata 结构一致则幂等成功，保留原记录。结构冲突报错，不覆盖。比较定义结构，不比较写入时间等存储属性，不推断代码等价性 |
| `create_invocation`、`save_checkpoint` | 对应 ID 重复即报冲突，即使内容相同也不覆盖 |
| `update_invocation` | 目标不存在报未找到错误，不隐式创建。单条 get 未命中仍返回 None |
| 两个 `append_*` | 在各自通道内按 `(invocation_id, sequence)` 唯一。与已存记录重复或同批内重复均报冲突，整批不写入 |

- 后端统一暴露可区分的存储冲突与未找到异常，不依赖数据库驱动异常类型。以上幂等规则不改变进程内 Registry 重复注册报错的语义。
- ID 只建立逻辑关联。创建 Invocation 不要求先保存 Workflow，写 Checkpoint 或 Event 不要求已有 Invocation。不隐式创建关联记录。后续数据库实现同样允许该写入顺序。
- 单次追加可以包含多个 Invocation 的同类事件，原子性覆盖整个调用。不同 Invocation 或不同通道可使用相同序号。

### 2.3 分页边界

- 普通列表返回 `Page(items, next_cursor)`，末页无下一游标。使用稳定排序和唯一身份打破并列，游标标记上一页末项的位置。同一过滤条件下向前插入新项不应使已返回记录重复。无需 offset、总数或自定义排序。
- Workflow 按 `(workflow_id, version)` 升序，Invocation 按 `(created_at, invocation_id)` 降序，Checkpoint 按 `(created_at, checkpoint_id)` 降序。游标与上述排序一致，更新状态或 updated_at 不改变 Invocation 排序位置。
- 两类事件各自按 sequence 查询，允许跳号。先按严格大于 `after_sequence`、严格小于 `before_sequence` 过滤。仅提供上界时取窗口最后 limit 条，其他情况取窗口最前 limit 条，页内始终升序。例：连续序号下同时传 100、500、limit=50 返回 101–150，仅传上界 500、limit=50 返回 450–499。

**3.2 验收**：建立可供后续 DatabaseStorage 复用的 Storage 契约测试。覆盖 14 个方法、缺失查询、版本隔离、过滤、轻量列表、并列排序及插入后翻页、部分更新、读写隔离、多快照共存、双通道相同序号及空洞、双向范围查询、批量写入失败原子性。无需 Host 实例或数据库。 补测重复写入与异常分类、无前置关联记录的独立写入、跨 Invocation 批内及批外冲突回滚、更新后翻页、双界限截取、四种字段状态和不可编码的审批请求。

## 3. Phase 3.3 — 契约与真实数据验证

1. 用真实 Core Workflow 获取原生 Checkpoint，严格编码，经 JSON 往返、MemoryStorage 保存与读取后解码，交给匹配的 Core `Invocation.from_checkpoint`，按需显式传入新 bindings，恢复并比较结果。直接调用 Core 验证数据可用性，不新增 Host 驱动方法。
2. 构造 Context.history 与挂起输出共享列表的场景。恢复后在 continuation 中追加值，断言结果与 Context 同驻留执行一致。另测关闭历史 Context 后快照仍完整，以及不可恢复的值不会生成有效快照。
3. 使用真实 Agent 模型和本地构造的嵌套消息、工具结果等验证编码、展示和恢复。按仓库规范将跨包测试放在根 tests/，不引入 Host 对 Agent 的运行时依赖，不调用外部服务。
4. 复跑 Host 回归与可复用契约测试，报告覆盖范围、失败及未验证限制。保留现有 Phase 2 行为与测试。

## 4. 后续集成边界（不在本期实施）

- 后续默认使用 MemoryStorage，显式 `Host(storage=None)` 保持纯运行路径。Host 只查询驻留原生状态、结果与 watch，Storage 只查询历史，上层 Server 按需组合。终态先驻留至 Host 关闭。
- Invocation 在 created、paused、suspended、completed、failed、cancelled 稳定边界更新同一条历史，运行中的实时状态由 Core 与事件提供。公开挂起信息随记录保存，暂停或挂起不自动生成 Checkpoint。手动保存与卸载前保存分别在 Phase 4.1 接入。
- 注册或创建的必要写入失败应报告操作失败。执行结果或事件保存失败独立报告，保留真实业务结果。手动快照失败报错，卸载前保存失败保留驻留实例。错误通知方式、并发控制、旧快照与已有历史的冲突处理另行设计。
- 不实现 Host 自动写入、Registry 自动同步、checkpoint/unload/load、终态释放、Fork、Rerun、删除或清理、跨方法事务、DatabaseStorage、实时订阅或后台写入管线。大对象、二进制及 Artifact 策略暂缓。
