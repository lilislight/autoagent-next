# Phase 4.1.3 — Checkpoint 与驻留管理

2027-01-02 · 设计已确认，待实施、待验收。依据 [DESIGN §8.8](../DESIGN.md)、[HD-023 至 HD-025](../DECISIONS.md) 和 [ROADMAP §7](../ROADMAP.md)。沿用 [Phase 3](PHASE3.md) 的严格编码和 [4.1.2](PHASE4.1.2.md) 的稳定边界、保存顺序及等待语义。

## 1. 目标与用法

同一个 Invocation 可以离开内存，再由持有对应 WorkflowIR 的 Host 恢复。保留原 ID，加载只恢复驻留，继续执行须另行调用 run、submit、respond 或 resume。Host 不回退已经保存的执行进度。

无 Storage 时由调用方保管原生快照。

```python
snapshot = await host.checkpoint(invocation_id)
await host.unload(invocation_id)
restored_id = await host.load(snapshot, bindings=new_bindings)
```

启用 Storage 时，可在卸载时一并保存。目标 Host 必须注册匹配的工作流版本并可访问相同历史。

```python
checkpoint_id = await host.unload(invocation_id, save_checkpoint=True)
restored_id = await host.load(checkpoint_id, bindings=new_bindings)
```

## 2. Host 公开契约

六个方法均为 async，沿用运行态、Loop 和错误体系。未配置 Storage 时，需要存储的方法明确报告能力不可用。不要隐式创建 MemoryStorage。

| 方法 | 结果与约束 |
| --- | --- |
| `checkpoint(invocation_id)` | 返回 Core 原生 dict。两种模式均可用，不编码、不写入、不改变进度。快照可能共享业务对象引用，按 Core 只读约定使用。 |
| `save_checkpoint(invocation_id)` | 需要 Storage。提取当前快照，严格编码并保存独立记录，成功返回新 checkpoint_id，保留驻留。 |
| `list_checkpoints(invocation_id, *, limit=50, cursor=None)` | 需要 Storage。返回 Page[CheckpointSummary]，沿用既有排序与游标。包含旧版本，不要求驻留或已注册，不读正文、不解码。 |
| `get_checkpoint(checkpoint_id)` | 需要 Storage。按 ID 读取并解码为原生 dict，用于查看、导出或迁移。允许读取旧进度，不注册、不执行、不要求当前有 IR。 |
| `unload(invocation_id, *, save_checkpoint=False)` | 默认只释放，返回 None。有存储且显式选择保存时先保存再释放，成功返回 checkpoint_id。 |
| `load(checkpoint, *, bindings=None)` | 无存储只接受原生 dict。有存储只接受 checkpoint_id 字符串，包括拒绝把 get_checkpoint 返回的 dict 直接传回。成功返回原 invocation_id。 |

不新增直接访问 Registry、Codec 或 Storage 的入口。原生快照中的业务对象不自动转换为 JSON。显式保存复用 CheckpointRecord.from_checkpoint 和注入的 Codec，strict=True，不允许降级。解码遵守已有可信类型边界。StorageOptions 的历史字段开关不裁剪快照，包括 save_context=False。bindings 不进入快照。

## 3. 可用状态与释放

| 当前状态 | 提取或保存快照 | 默认卸载 | 保存并卸载 |
| --- | --- | --- | --- |
| created、paused、suspended，且无活动驱动 | 允许 | 允许 | 有 Storage 时允许 |
| running、pausing、cancelling，或后台提交仍排队 | 拒绝 | 拒绝 | 拒绝 |
| completed、failed、cancelled | 拒绝 | 允许 | 拒绝，保留结果 |

- Core 负责原生快照与非终态卸载准入。非终态调用 Core unload，终态直接移除 Host 引用。移除驻留表、排序索引和相关观察、任务及错误引用，不保留空壳，不删除历史。结束旧 watch，恢复后重新订阅。外部仍持有的对象不承诺回收。
- 默认卸载不创建快照、不检查已有快照是否足够恢复。无可用快照时可能无法继续执行。无 Storage 时卸载后 Host 不保留查询记录。启用 Storage 时历史仍可查，resident=False，原生结果、观察及控制不可用。
- 禁止自动卸载终态、自动在挂起或暂停时保存。普通 checkpoint 与随后单独调用的 unload 之间允许其他操作。需要保存和释放对应同一进度时使用组合调用。

## 4. progress_version

- Host 管理非负整数。InvocationRecord、CheckpointRecord 及对应构造路径携带 progress_version，InvocationUpdate 支持部分更新，未提供保持原值。保持已有独立构造调用可用，初始默认 0。CheckpointSummary 投影同一版本，便于区分多份记录。同步调整 MemoryStorage 的校验、复制、更新与读取。Core 快照格式、Workflow version 和事件序号不变。
- 创建为 0。每次新的稳定执行边界递增一次，包括独立暂停、取消、异常终态及连续两轮同状态挂起。稳定状态下成功接受一次 respond 批次递增一次，与剩余挂起集合同时更新。执行中回复由下个边界覆盖。resume 只计实际边界，多个等待者、重复提交、拒绝操作、单纯观察均不额外递增。
- 复用 4.1.2 的边界所有权，在捕获更新时确定版本，与对应数据一次写入，按 ID 有序提交。不得为版本另加一次写入。保存快照、查询、卸载及加载本身不递增。每次保存产生新快照 ID，保存当前进度。
- 有 Storage 时，快照版本必须等于对应 InvocationRecord 的版本。相同进度下保存的多份快照均可恢复，任一新进度使全部旧快照不可恢复。不能用最新 checkpoint_id、时间戳、状态相同或事件序号代替比较。旧记录不删除。
- 等待该 ID 在先的写入完成后再执行保存并卸载。若已知当前边界未成功保存，不能把旧版本贴到新快照上。无法确认一致时显式保存失败并保留驻留，普通卸载仍遵守显式释放语义。保存失败不回滚 Core 进度，保留 4.1.2 错误可见性。
- 校验依据限于成功保存的进度。进程在运行中退出或新进度写入失败后，历史可能仍指向之前的边界。此版本不提供防止外部副作用重放的保证。无 Storage 时由调用方负责时效性。

## 5. 恢复与并发

1. 有 Storage 时按 ID 读取快照记录与对应 InvocationRecord，拒绝缺失、终态历史、身份或状态不一致、进度不符。先检查记录头，再解码并核对正文的 Invocation ID、Workflow ID、版本与状态。无存储时直接从原生快照解析身份。任何模式均不允许覆盖已驻留或正在创建、加载的同 ID 实例。
2. 仅以 ID 和精确 Workflow 版本查本地注册表，不推断 latest、不从历史重建代码。复用创建时的默认 bindings 与调用方覆盖规则，调用 Core Invocation.from_checkpoint 做最终校验与恢复。失败释放预留，不发布半成品，不修改已有历史。
3. 成功后按原 ID 恢复索引与驻留。有历史时沿用原 created_at、保存配置、进度和边界时间，不重新 create_invocation，不覆盖 Input。无存储时按本次重新驻留时间初始化 Host 本地时间信息。保留挂起请求和状态，不自动回复、不启动驱动。
4. 同一 Host 内按 ID 协调冲突。保存并卸载过程中不得让 submit、run、resume、respond、pause、cancel 或另一管理操作穿插改变目标进度。显式保存、编码或 Storage 调用失败时不释放。释放前处理在先写入，避免旧回调影响重载后的新实例。不得让管理操作阻塞其他 ID 或用全局锁包围执行。
5. 遵守现有关闭与取消语义，清理预留，禁止关闭后发布。组合调用保证本 Host 的操作顺序，不承诺跨存储事务。若写入已提交而后续释放未完成，允许留下可查询的快照，不做补偿删除。不得为此扩展 Storage 事务或引入后台写入管线。

## 6. 验收

- 真实 Core 验证无存储原生往返、Codec 零调用、错误参数模式、缺失记录、未注册版本、同 ID 驻留冲突、重新注入 bindings、恢复后不自动执行。
- 共享 MemoryStorage 的两个 Host 先后交接。覆盖三种稳定状态、终态手动释放、不可操作状态、旧观察结束、重新订阅、索引及分页、未被外部持有的对象可释放。
- 同一进度保存 CP1、CP2，分别验证可恢复。部分 respond 或再次执行后两者均拒绝，仍可列出和读取。最新快照之后已完成也拒绝。覆盖多等待者一次递增、失败更新、原有部分更新与时间排序不变。
- 注入严格编码、解码、存储故障及阻塞。证明保存失败保留驻留、组合操作不夹入回复或执行、并发加载至多一个成功、其他 ID 可继续执行。验证 Context 历史关闭时仍能严格恢复快照和共享引用。
- 保留 4.1.1、4.1.2 回归，按仓库规范运行 Host 严格警告与隔离测试、跨包验证、Ruff、构建，提交实施报告。范围限 Host 实现、测试、示例及报告。禁止修改 Core、Agent。排除 Fork、回退、Replay、自动释放、数据库迁移、跨进程互斥、事件管线与自动故障恢复。
