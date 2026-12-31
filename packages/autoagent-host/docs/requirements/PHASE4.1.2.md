# Phase 4.1.2 — Invocation 生命周期持久化与统一查询

2026-12-31 · 设计已确认，待实施。依据 [DESIGN §8](../DESIGN.md)、[HD-021、HD-022](../DECISIONS.md)。复用 [Phase 3 数据层](PHASE3.md) 与 [4.1.1 的 Host 入口](PHASE4.1.1.md)。

## 1. 创建与配置

```python
async with Host(workflows=[workflow], storage=MemoryStorage()) as host:
    key = await host.create_invocation(
        workflow.id, input=data,
        storage_options=StorageOptions(save_context=True),
    )
    await host.submit(key)
    result = await host.wait(key)
    detail = await host.get_invocation(key, include_data=True)
```

- 在既有 create_invocation 新增可选关键字 `storage_options: StorageOptions | None = None`，返回 ID。每个实例独立使用 Phase 3 默认值，保存 Input、Outputs、两种事件，Context 默认关闭。基本信息和 Errors 必存。事件开关随记录保留，采集与 runtime_event_level 留给 Phase 5。bindings 永不保存。
- `storage=None` 接受但忽略保存选项，保留原生对象。创建、控制、查询均不调用 Codec，不建立历史副本或额外写入任务。
- 仅从当前注册项解析 IR，沿用版本选择、bindings 合并及 Core 校验。显式 ID 在本 Host 已驻留或正在创建时拒绝重复。底层 Storage 在其自身范围原子拒绝历史重键，禁止先查后写、覆盖或隐式恢复。
- 构造 Core Invocation 后取同一创建时间，复用 InvocationRecord.from_result。原始 input 仅在创建时编码一次，正确映射 Host 与 Record 的缺省标记。区分未保存、未提供、显式 None 和实际值。entry、版本、保存选项和初始状态来自该次创建。
- 配置存储时先 await storage.create_invocation(record)，成功后才发布驻留项并返回 ID。失败或取消须释放预留，未发布实例不可控制。关闭后不得迟到发布。若后端已经提交，不承诺跨系统回滚，已有历史不可被重试覆盖。

## 2. 何时保存

每个 ID 只维护一条最新记录。历史表示最后成功保存的稳定边界及其后接受的稳定态回复。实时状态由 Core 提供。历史 created 不能证明从未运行，历史 suspended 也不能证明当前仍待审批。

| Core 事实 | 操作 |
| --- | --- |
| created | 仅创建时插入 |
| running、pausing、cancelling | 不写中间状态 |
| paused、suspended、completed、failed、cancelled | 每个新边界调用一次 InvocationUpdate.from_result，保存 status、updated_at、outputs、context、suspensions、errors |
| paused 或 suspended 下成功 respond | 仅更新编码后的公开 suspensions 与 updated_at。清空时显式写空集合 |
| running 或 pausing 下成功 respond | 由下一稳定边界保存 |
| 提交排队、重复 submit、wait、watch、查询、Core 拒绝操作 | 本身不触发写入 |

保留 Phase 3 的普通历史编码及局部降级策略。后续更新不再发送 Input，未更新字段沿用 UNSPECIFIED。回复不主动驱动，全部回复后也不推断下一状态。挂起和暂停不自动创建 Checkpoint。

## 3. 去重、顺序与错误

1. 前台 run、后台 submit 的实际驱动以及启动新驱动的 resume 负责其边界。加入已有驱动的 resume、pause、cancel 共享该次保存完成信号。无驱动时直接改变状态的 pause、cancel 自行负责。覆盖关闭引发的实际取消。不能用后台 task 是否存在来判断前台是否在驱动。
2. 同一边界只编码一次、调用一次更新。连续两次 suspended 可能代表不同结果，不能按状态字符串去重。不得依赖 Core 私有字段、轮询 watch 或开启 RuntimeEvent。控制权归 Core，不预判操作合法性，不复制状态机。异常路径若已形成新终态也要保存，保留原始异常、取消和 traceback 语义。
3. 在边界取得结果后、让出执行权前同步编码，避免后续业务对象变化污染快照。按同一 ID 的发生顺序串行调用 Storage，包含 respond 局部写入。不同 ID 可并行。不跨 Core 执行持有写锁，不因等待保存阻塞运行中任务的控制。等待方取消不得取消共享驱动或共有保存。
4. submit 仍立即返回，无人 wait 也要保存。正常等待同一边界的调用方在该次保存尝试结束后返回。wait 不重复写入。保留 Phase 2 的重复提交、前后台调用、观察、Loop 归属和终态驻留语义。
5. Storage 方法正常返回即视为保存成功，后续读取应可见。事务、物理写入、批次及重试由后端决定。Host 不建立第二套写入队列，不缓存完整历史。
6. 创建失败直接报错。执行或回复已生效后，编码或写入失败不得掩盖业务结果、异常或已接受的回复。记录结构化日志并在驻留详情提供最近一次保存错误摘要（操作、时间、错误类型与安全简述），不留异常栈对象或业务载荷。完整边界更新成功后清除，局部成功不得掩盖之前的完整保存失败。错误标记仅驻留。存储读取失败直接传播，不能伪装成查无数据。

## 4. 面向应用的查询

### 4.1 列表

`await host.list_invocations(*, workflow_id=None, status=None, resident=None, limit=50, cursor=None) -> Page[InvocationInfo]`

原有 list 返回值改为 Page，更新调用示例及测试，使用 items 与 next_cursor。保留 invocation_id、workflow_id、workflow_version、status、has_active_drive、suspension_count、created_at、updated_at，增加 resident 和 error_count。has_active_drive 沿用 Phase 2 的未完成后台提交语义，纯历史为 False。

- 默认按 ID 合并，当前驻留项覆盖历史。resident=True 只查驻留，False 只查未驻留的历史。无存储时 False 返回空页。
- 先确定驻留优先级再筛选。即使驻留项不符合 status，也必须遮蔽该 ID 的旧历史。例如历史 suspended、当前 running，筛选 suspended 不能返回该 ID。
- 按 (created_at DESC, invocation_id DESC) 稳定分页，创建时间与存储一致。使用不透明游标，校验过滤条件，末页无游标。按需合并摘要流，跳过重复项、补足当前页，避免为很小的第一页遍历全部重叠历史。不得加载记录正文或执行 Codec。参见 [4.1.1 审查](../reviews/PHASE4.1.1-REVIEW.md)。

### 4.2 详情与原生结果

`await host.get_invocation(invocation_id, *, include_data=False)` 返回统一详情，保留原摘要字段访问，附最近保存错误及可选 data。驻留优先，否则从历史投影。两者均无则抛既有未找到异常。驻留且未要求 data 时不读取 Storage。

- 默认 data=None。显式要求时只读取已保存记录，不临时编码驻留对象。无存储或该驻留项无历史时 data=None。
- data 保留历史 status、updated_at、entry、storage_options、input、outputs、context、errors、suspensions。展示值经 Codec.json_view 投影，不自动 decode 业务类。沿用四态区分，可用独立字段标记表达，不将内部哨兵直接输出为 JSON。结果与内部存储隔离。
- 顶层 status 可为 running，同时 data.status 为 suspended。分别标明当前状态与保存边界，不拼接不同时间的业务字段。调用方如需实时原生内容，使用 get_result，自行处理展示转换。
- get_result、watch、wait 和执行控制只面向驻留对象。仅有历史时不得恢复、启动或返回伪造的原生结果。无新增公开 Storage、历史代理或 Codec 方法。

## 5. 验收与范围

- A 创建。真实 MemoryStorage、无存储与计数 Codec，覆盖默认和自定义选项、缺省与显式空值、同 ID 并发、历史冲突、失败释放和重试。
- B 执行。可控 Storage 阻塞、失败、计数。覆盖前后台、无人等待、运行中 pause/cancel/resume 共享边界、连续两次挂起、独立取消、部分和全部回复、非法操作、原生异常、等待者取消、同 ID 写入顺序及不同 ID 并行。核对写入次数和内容，确认未重复编码、未重写 Input、未丢失业务异常。
- C 查询。跨 Host 复用 MemoryStorage，覆盖驻留遮蔽、历史独有、状态过滤、同时间排序、跨页去重、重叠分页读取次数、详情数据隔离、保存错误可见及清除。验证无存储查询零转换和纯历史不可控制。
- 仅修改 autoagent-host 及相关测试、示例和报告。复用已有组件，清理被替代逻辑。禁止修改 Core、Agent 或另建持久化框架。Checkpoint / unload / load、自动释放、统一失败通知、数据库、事件管线、Server 与 UI 留待后续。
- 按仓库规范运行 Host 严格警告测试、隔离测试、跨包验证、Ruff 和构建，记录命令、结果、兼容性变更与未验证项，等待正式验收。
