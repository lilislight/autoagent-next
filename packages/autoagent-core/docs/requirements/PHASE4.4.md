# Phase 4.4 — Checkpoint, Load/Unload & Serialization

## 1. 目标、基线与范围

基于已验收的 `core-simplification`（需求编写基线 `e258d21e9dcab59b0a739887627935ba439ac93c`）。实现外部主动保存稳定 Invocation、释放其全部 Core 运行状态、在需要时重新加载并继续执行；同时提供统一 JSON 序列化。保持 Core 独立、零第三方运行时依赖、直接执行与原生业务数据模型。以 DESIGN §12.4、DEC-031–032 为正式契约；本阶段不是旧 Phase 4.4.0 原型的移植。

**本阶段实现：** 默认及可扩展 JSON Codec；RuntimeEvent/UserEvent 按需双向序列化；Checkpoint 自动序列化；Unload/Load；Workflow ID + Version；必要时间及 Event 连续性。

**明确不实现：** 运行中及终态 Checkpoint；Commit Point/Commit Sequence、State Operation、StateCommitted、Hybrid、Replay/Fork、自动/周期 Checkpoint、自动宕机恢复、可靠日志确认、RecoverySink、CheckpointPolicy、数据库、Host/Session/Worker 管理、Workflow Revision/Graph Fingerprint/迁移。不得预建对应抽象。既有 4.1–4.3 功能、EventSink 与所有权契约不改变。

## 2. 统一 JSON Serialization

### 2.1 职责与 API

Core 提供统一 Codec 与各记录的编解码入口，调用方无需理解 Core 内部结构。概念用法（不锁定类/函数布局）：

```python
codec = Codec()
codec.register(MyType, type_id="app.my_type", encode=encode_my_type, decode=decode_my_type)

json_data = event.to_json(codec=codec)
restored = RuntimeEvent.from_json(json_data, codec=codec)
```

默认 Codec 可直接使用；用户只为特殊业务类型注册双向转换。Core 自身类型由显式转换处理，包含 RuntimeEvent 的 payload/timing/scope/路由、错误等结构及 UserEvent 元数据；业务数据递归编码。Checkpoint 使用同一 Codec；不提供多个存储格式或独立 Serializer 类体系。不需要 Runtime 绑定 Codec，不新增正常执行数据校验或自动转换，不引入第三方依赖。

### 2.2 默认类型与扩展

- 默认支持 None、bool、int、有限 float、str、list、dict、tuple、set/frozenset、bytes（如 Base64）、UUID、date/datetime 等常见可无损双向转换的标准类型。对非字符串 dict key 完整保留类型或明确报错；时间类型不能正确保留语义时拒绝。禁止隐式把 tuple/bytes/datetime/非字符串键等变为不同类型而声称成功。
- 类型标记与用户字典内容无冲突，嵌套类型正确处理。区分 None、UNSET、Event 无 data 和 data=None；保留必要顺序、标识及结构值。编码失败、非法 JSON/格式版本、未知类型、无法解码时明确报错。NaN/Infinity、循环引用及未支持类型不得静默转换。
- 自定义类型通过显式稳定 type_id、Python 类型、encode/decode 注册，允许复用 to_dict/from_dict、Pydantic model_dump/model_validate 等现有方法；默认不自动推断 Enum、Dataclass、Pydantic、自定义 Class，不按数据动态导入任意模块、不使用 pickle。处理注册冲突；用户定义转换负责业务类型恢复正确性。默认值语义，不保证对象身份或跨字段共享引用。
- 格式版本用于识别/校验 JSON 契约，不是 Workflow Revision；不实现自动 migration。具体标记格式由实现选择并测试。

### 2.3 Event 交付

RuntimeEvent 和 UserEvent 仍以原生对象同步交付；只在外部调用时序列化，持久化 Sink 应在同步接收时编码稳定数据再缓冲或异步写入。LoggingEventSink 无需编码；Basic/Standard/Full、Off、User Event 配置、mapper 及异常隔离保持现状。外部直接调用编解码遇错抛出；Sink 内异常继续遵守现有 EventSink 的隔离语义。不记录额外的 Checkpoint、Unload 或 Load Event。

## 3. Checkpoint / Unload / Load

### 3.1 公开行为及稳定边界

三个独立同步操作：checkpoint() 创建独立 JSON 状态快照，不 Pause、不卸载；unload() 卸载运行状态，不隐式创建/缓存 Checkpoint、不 Cancel；load(...) 重建状态，不启动执行。可以先 checkpoint 后继续 run，也可以 checkpoint → 外部保存 → unload → 外部读取 → load → run/resume。

| 生命周期 | Checkpoint / Unload |
| --- | --- |
| created | 支持 |
| paused / suspended | 支持 |
| running / pausing / cancelling | 拒绝 |
| completed / failed / cancelled | 不支持，沿用终态自动清理 |

稳定要求当前 Runtime 已完成全部相关结算，不存在活跃 Segment/Handler、Hook、未完成调度结算或边界 Event 交付。不能仅凭 status 或 `_active is None` 判定；尤其检查同步 EventSink/Mapper 重入、边界状态发布与事件序号更新之间的窗口、停驻时 respond 的原子结算。普通调用在既有控制方法返回后可创建 Checkpoint。拒绝或编解码失败不得改变原 Invocation、追加业务错误或产生部分恢复状态。沿用 owning loop 控制约束；不要引入全局锁、强制额外 Pause 或新的执行阶段。

### 3.2 Unload 与外部对象

Invocation 由外部持有，不等于 RuntimeState。Unload 解除 Core 对 RuntimeState、Observation、Recorder/trace、业务数据、调度、物理资源及旧执行环境的持有；只保留稳定身份及必要非运行配置，不保留完整 Result、Checkpoint 或替代状态副本。不是 Cancel，不代表新的执行终态，也不增加生命周期 Event。无需检查外部已经保存 Checkpoint；外部承担主动丢弃状态的后果。外部自己持有的 Result/Event/业务值等引用不在 Core 释放保证内。

Loaded/Unloaded 仅表示是否驻存运行状态，不新增执行生命周期枚举；卸载状态不得 run/pause/cancel/respond/resume、创建 Checkpoint 或伪造当前 result。既有 watch 等待者不能因卸载永久挂起：释放/通知并明确结束其对已卸载状态的观察，不能保留旧 RuntimeState；具体错误/API 表示由实现决定并记录。加载目标为未驻存对象，不能隐式覆盖运行中的状态。非法管理操作使用明确控制错误，不静默成功。

### 3.3 Load 与身份

支持同一外部 Invocation 对象在 Unload 后加载，也支持在另一进程由 Checkpoint 构建 Invocation；可共用内部重建逻辑，具体 API 签名由实现确定。Workflow/IR、EventSink、Codec 由调用方提供/绑定，不序列化执行定义或服务资源。加载完成才发布可用状态；失败不改变原对象。保留 Invocation ID、Suspension ID、入口和原 created/paused/suspended 状态，恢复响应接受、Map 进度、Retry 与未消费结果。Load 不调用用户 Handler、Continuation、Mapper、Hook、Condition 或 Scheduler 的已执行初始化，不产生 InvocationCreated 等历史事件；首次 run 的初始化仅适用于真正 created。恢复后使用原 run/respond/resume/pause/cancel 语义，重新建立当前执行环境的 owner，不恢复旧 loop。Core 不负责全局去重、fencing 或防止外部同时驱动相同 ID。

### 3.4 Workflow 兼容性

Checkpoint 包含 Workflow ID + Version；Workflow 与 WorkflowIR 提供并传递 Version，保留现有合法构造的兼容性（未显式声明版本时采用一致的默认版本，具体值/类型由实现说明）。Load 仅比较 ID/Version 与校验必要记录格式、字段和引用一致性，不计算图结构指纹、代码哈希、Revision，不自动迁移或推断语义兼容性。开发者负责更新 Version。JSON Schema Version 独立于 Workflow Version。

## 4. 可恢复状态与时间

以现有 RuntimeState 为唯一 live 权威状态，仅主动创建时提取完整可恢复逻辑状态，禁止 mirror、常驻 Recorder 或 State Operation 采集。以下为语义要求，不锁定私有 DTO 或字段名称：

| 保存 | 内容 |
| --- | --- |
| 身份与生命周期 | Invocation/Workflow ID、Version、入口、created/paused/suspended、格式版本 |
| 业务值 | 尚需使用的原始 Input、Live Context、固定 mapped input、未消费 Output、Map 已完成 Slot 的必要值、挂起 Request/Segment Output/已接受 Response |
| 执行进度 | Occurrence、Unit/Attempt/Segment、Map cursor/remaining/pending、合法 Continuation 目标与参数、Retry 顺序及剩余预算；不把合法 None 当成未完成 |
| 调度事实 | ready/runnable/retry 的顺序、Activation、Resolution/Boundary、Scope、根节点和 Loop 失败/完成标记、已消耗依赖的必要失败事实等；不能仅保存可重建索引而丢失原始事实 |
| 公开结果 | 已产生出口结果、已确认错误、有效挂起及必要 Observation |
| 事件连续性 | Runtime Event 与 User Event 独立计数、必要在途 Node/Segment trace 与已累计时间、有效挂起对应的调用身份 |

重新构造可无损推导的 consumers、Scope/依赖索引及计数；保持真实调度顺序，不重跑业务代码。已释放的业务值、历史 Attempt/Segment、Chunk、临时 reducer、无消费者输出不得为了快照重新驻存。Workflow/IR、函数、EventSink、Codec、Task、Coroutine、Future、Timer、Lock、watch waiter 和进程资源不序列化；稳定边界无需保存活动调用栈。RuntimeState 私有结构可演进，不为序列化强制公开所有字段。

- Retry Backoff 采用可跨进程恢复的期限/等价表示，卸载期间继续经过；加载后在当前 loop 重建剩余等待，已到期立即具备资格。不可直接复制旧 loop 的单调时钟原点。
- Timeout 保留原 Attempt 剩余预算，等待、卸载不消耗；Retry 仍按旧语义重置新 Attempt 预算。保留已累计计时，卸载时间不计入实际 Operator 执行时间；不丢失未完成 Node trace 的必要进度。
- Runtime/User Event Sequence 独立延续，包括已生成但 Sink 交付失败的编号；保存/加载/卸载不新增 Event。加载可使用外部配置的 Sink，不能因关闭后重新启用而重用同一逻辑 Invocation 已生成编号。记录历史及持久化可靠性由外部决定。Off 不新增普通执行采集。

## 5. 验收要求

### 5.1 功能与正确性

- 默认 Codec、嵌套及显式自定义类型的往返，保留类型、None/UNSET、标记冲突、非字符串键、未知类型、非法 JSON、循环引用、失败清晰性；不支持业务对象仍能正常执行。RuntimeEvent 各类结构和 UserEvent 六阶段的代表性往返，保持 Level、原生引用交付、Sink 异常隔离和 User Event 独立性。
- Created、Paused、Suspended 的 Checkpoint/Unload/Load 正反例；所有非法状态及同步重入窗口；Checkpoint 不自动卸载/暂停，Unload 不自动保存/取消；可保存后原地继续，卸载后同对象加载及新进程加载；JSON 产生后修改原对象不会改变已保存数据；无部分加载/失败副作用。
- 使用真实 Workflow 覆盖普通 Chain、分支/Join、Loop（含嵌套及失败传播）、并行 Map 部分完成、Stream 最终结果、Retry Backoff、Timeout 预算、多个 Suspension、已接受未消费 Response、累计结果/错误及 FailurePolicy。与同一稳定点不卸载的执行对照，证明已完成工作不重做、结果/响应/调度事实不丢失；验证 ID、Version mismatch、计数连续性、无新增管理 Event。
- 至少一次真实跨进程 JSON 文件往返、重建同 ID/Version Workflow，销毁原执行状态后继续；外部副作用不承诺 exactly-once。覆盖不同单调时钟原点与经过时间。验证弱引用/驻存释放、已卸载对象不能控制、观察等待不保留旧 RuntimeState、终态原有清理不退化。
- 保留既有合法行为与全部有效测试；不得为实现便利引入类型约束、调整控制矩阵或改变调度/Hook/边界顺序。必要语义冲突报告 Owner，不擅自改变。

### 5.2 性能、验证与交付

基于 `core-simplification` 同环境、同工作负载对照普通执行（Event Off/Basic/Standard/Full、User Event 代表配置；Chain、Map、Stream、Context 等），验证未使用 Checkpoint/Serialization 时没有新增状态记录或编码成本，披露实际时间与驻存差异。测量典型和较大稳定状态的 Checkpoint 编码大小、创建时间、Load 重建时间、Unload 内存释放；不要求复跑旧 Full/Delta/Hybrid 实验或建立宕机容灾基准。不得以性能为由降低已批准契约。

按 AGENTS.md 从仓库根通过 uv 执行相关 Core/workspace/isolated 测试、lint、格式与构建；报告基线/实际命令、结果、原始 Benchmark、失败与限制。源码、测试、必要示例和报告随实现交付，正式报告位于 docs/reports/，基准脚本与原始结果位于 benchmarks/。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements；提交并 push 当前开发分支后停在 Review，不自行验收、合并或启动后续延期能力。
