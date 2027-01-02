# Phase 4.1.3 实施报告 — Checkpoint 与驻留管理

- **日期**：2027-01-02
- **分支**：`host`
- **设计基线**：`1f96d93`（依据 `DESIGN.md §8.8`、`DECISIONS.md HD-023 至 HD-025`、`ROADMAP.md §7` 与 `requirements/PHASE4.1.3.md`）
- **状态**：实施与全量验证已完成，待独立审查与负责人正式验收

## 1. 实施范围与完成概况

严格遵循 `PHASE4.1.3.md` 一次性完成数据层 `progress_version` 演进、Host 六个异步快照与驻留管理接口、同 ID 并发协调及全量验收测试，复用 Phase 3 严格编码（`strict=True`）与 Phase 4.1.2 的稳定边界所有权（`_DriveSession`）、有序写入（`save_tail`）和错误可见性语义。未修改 `autoagent-core`、`autoagent-agent`、`uv.lock` 或已确认的设计、需求、决策及路线图文档。

### 1.1 数据层 `progress_version` 演进（§4、HD-025）

1. **记录与摘要模型（`records.py`）**：
   - `InvocationRecord`、`CheckpointRecord`、`CheckpointSummary` 新增末尾字段 `progress_version: int = 0`（默认 `0`，兼容全部既有独立位置/关键字构造调用）；`CheckpointRecord.to_summary()` 自动投影同一 `progress_version`。
   - `InvocationRecord.from_result(...)` 与 `CheckpointRecord.from_checkpoint(...)` 新增可选关键字参数 `progress_version: int = 0`，校验非负整数（拒绝负数及 `bool` 等非 `int` 类型）。
   - `InvocationUpdate` 与 `InvocationUpdate.from_result(...)` 新增 `progress_version: int | UnspecifiedType = UNSPECIFIED`，未指定时保持已存原值不变。
2. **存储校验与隔离（`storage.py`）**：
   - `MemoryStorage` 在 `create_invocation`、`update_invocation`（非 `UNSPECIFIED` 时）与 `save_checkpoint` 中校验 `progress_version` 为 `>= 0` 的 `int`。
   - `_clone_invocation`、`_clone_checkpoint` 与部分更新完整保留 `progress_version`，不影响 `(created_at, invocation_id)` 或 `(created_at, checkpoint_id)` 降序游标稳定性。

### 1.2 Host 公开接口与状态准入（§2、§3、HD-023、HD-024）

六个新增方法均为 `async def`，统一执行 `_require_running` 生命周期与所属 Event Loop 归属检查；未配置 `Storage` 时不隐式创建 `MemoryStorage`，需要存储的方法显式抛出 `StorageNotConfiguredError`；不暴露 `Registry`、`Codec` 或 `Storage` 实例。

| 方法 | 实现要点与状态约束 |
| --- | --- |
| `checkpoint(invocation_id) -> dict[str, Any]` | 有无 `Storage` 均可用；拒绝运行中（`running` / `pausing` / `cancelling`）、后台提交排队、终态及同 ID 管理冲突；直接返回 Core `invocation.checkpoint()` 原生 `dict`，不编码、不落库、不递增 `progress_version`。 |
| `save_checkpoint(invocation_id) -> str` | 需要 `Storage`；仅允许无活动/排队驱动的 `created`、`paused`、`suspended`；等待该 ID 在先写入 `save_tail` 完成后校验当前边界进度已一致落库，提取原生快照并通过 `CheckpointRecord.from_checkpoint(..., codec=self._codec, progress_version=...)`（`strict=True`）保存新 `checkpoint_id`，保留驻留。 |
| `list_checkpoints(invocation_id, *, limit=50, cursor=None) -> Page[CheckpointSummary]` | 需要 `Storage`；委托 `storage.list_checkpoints` 返回包含旧 `progress_version` 的摘要分页，不要求驻留或已注册 Workflow，不读正文、不调用 `Codec.decode`。 |
| `get_checkpoint(checkpoint_id) -> dict[str, Any]` | 需要 `Storage`；缺失抛 `CheckpointNotFoundError`；通过注入的 `Codec.decode` 解码为原生 `dict`（遵守已配置的可信模块/类型边界），允许读取旧进度或终态前的历史快照，不注册、不执行、不要求本地存在 `WorkflowIR`。 |
| `unload(invocation_id, *, save_checkpoint=False) -> str \| None` | 默认 `save_checkpoint=False` 在有无 `Storage` 下均可释放 `created` / `paused` / `suspended`（调用 Core `invocation.unload()`）及终态 `completed` / `failed` / `cancelled`（直接移除 Host 引用），返回 `None`。`save_checkpoint=True` 需要 `Storage`，终态显式拒绝并保留驻留结果；稳定非终态在同一按 ID 管理区间内先完成严格编码与 `storage.save_checkpoint`，成功后再释放驻留并返回 `checkpoint_id`，任一失败均保留驻留。释放时等待在先 `save_tail`、移除 `_invocations` 与 `_invocation_order`、清理任务/错误引用并关闭该 ID 关联的 `_HostWatch`（不影响其他 ID 的观察）。 |
| `load(checkpoint, *, bindings=None) -> str` | `storage=None` 时仅接受原生 `dict`（拒绝 `str`）；启用 `Storage` 时仅接受 `checkpoint_id: str`（显式拒绝把 `checkpoint` 或 `get_checkpoint` 返回的 `dict` 直接传回）。拒绝覆盖已驻留或正在创建/卸载/加载的同 ID（`InvocationAlreadyExistsError`）。仅按 `(workflow_id, workflow_version)` 精确查本地注册表（不推断 `latest`），复用默认 `bindings` 与单次调用浅合并规则调用 `Invocation.from_checkpoint` 恢复原 ID，不自动回复、不启动驱动。 |

### 1.3 进度递增、一致性校验与同 ID 并发协调（§4、§5）

1. **`progress_version` 单次递增与一次写入**：
   - `create_invocation` 初始化为 `0`。
   - 复用 Phase 4.1.2 `_DriveSession` 边界所有权，在 `_capture_new_boundary` 捕获每个新稳定边界（含独立 `pause` / `cancel`、异常终态、关闭取消及连续同状态 `suspended`）时递增 `+1`，随单次 `InvocationUpdate.from_result` 一并有序提交，绝不额外增加第二次写入。
   - `paused` 或 `suspended` 稳定态下成功接受一次 `respond` 批次时递增 `+1`，与剩余 `suspensions` 和 `updated_at` 在同一次 `InvocationUpdate` 中原子提交；`running` / `pausing` 中的回复不单独递增，由后续稳定边界统一覆盖；多等待方、重复 `submit`、被拒绝的操作、观察、快照保存/查询及卸载/加载均不递增。
2. **未落库进度保护与恢复校验**：
   - `_InvocationEntry` 同时追踪内存进度（`progress_version`、`boundary_version`）与已确认落库进度（`persisted_progress_version`、`persisted_boundary_version`）。若当前边界写入失败（即使随后一次局部 `respond` 写入成功但底层边界状态仍未落库），`save_checkpoint` 与 `unload(save_checkpoint=True)` 均显式抛出 `StorageConflictError` 并保留驻留与原有 `last_save_error`，绝不将旧版本贴到新快照上。
   - 有 `Storage` 的 `load(checkpoint_id)` 先读取 `CheckpointRecord` 并通过 `_pending_invocations` 预留 `invocation_id`，再读取 `InvocationRecord`：先校验非终态、记录头 `(invocation_id, workflow_id, workflow_version, status)` 与 `progress_version` 完全相等（同一进度下的多份快照如 `CP1`、`CP2` 均可恢复，任一新进度或终态使旧快照全部不可恢复），再解码并核对快照正文字段，最后通过本地精确版本 `WorkflowIR` 与 `Invocation.from_checkpoint` 恢复，并沿用历史 `created_at`、`updated_at`、`storage_options` 与 `progress_version`（不重新调用 `create_invocation`，不覆盖 `input`，保持 `list_invocations` 创建时间排序不变）。
3. **按 ID 协调与跨 ID 并行**：
   - 通过条目级 `entry.managing` 与 ID 级 `_pending_invocations` 协调同 ID 冲突：`save_checkpoint` / `unload(save_checkpoint=True)` 执行期间拒绝同 ID 的 `submit`、`run`、`resume`、`respond`、`pause`、`cancel` 及其他管理调用穿插修改目标进度；并发 `load` 同一 ID 至多一个成功；无任何全局执行锁，其他 `invocation_id` 可并发创建、执行、保存、卸载与恢复。

## 2. 新增公开 API 与错误类型清单

| 类别 | 名称 | 说明 |
| --- | --- | --- |
| `Host` 方法 | `checkpoint`, `save_checkpoint`, `list_checkpoints`, `get_checkpoint`, `unload`, `load` | Phase 4.1.3 六个异步快照与驻留管理接口 |
| Record 字段 | `InvocationRecord.progress_version`, `InvocationUpdate.progress_version`, `CheckpointRecord.progress_version`, `CheckpointSummary.progress_version` | 非负整数进度版本（默认 `0` / `UNSPECIFIED`，向后兼容） |
| 错误类型 | `StorageNotConfiguredError(StorageError, RuntimeError)` | 未配置 `Storage` 时调用需存储的快照接口抛出 |
| 错误类型 | `CheckpointNotFoundError(HostError, LookupError)` | 按 `checkpoint_id` 读取或加载不存在的快照时抛出 |
| 错误类型 | `CheckpointConflictError(HostError, CheckpointError)` | 快照身份、状态、终态历史或 `progress_version` 校验冲突时抛出（同时兼容 `HostError` 与 Core `CheckpointError` 捕获） |

## 3. 验证命令与实际结果

所有验证命令均在仓库根目录通过 `uv` 实际执行：

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（113 passed in 4.46s） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（113 passed in 6.39s） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed in 0.86s） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1213 passed, 43 skipped in 23.66s；含 `autoagent-core` 全部 926 项测试，43 个 skip 为 `autoagent-agent` 需外部真实 API Key 的既有 live 测试） |
| Ruff Lint 检查 | `uv run ruff check .` | **通过**（All checks passed!） |
| Ruff Format 检查 | `uv run ruff format --check .` | **通过**（189 files already formatted） |
| Host 构建打包 | `uv build --package autoagent-host` | **通过**（成功构建 `autoagent_host-0.1.0.tar.gz` 与 `autoagent_host-0.1.0-py3-none-any.whl`） |
| Git 空白与补丁检查 | `git diff --check` | **通过**（无输出，0 退出码） |

## 4. 结论分类（已确认事实、未验证项与后续边界）

- **已确认事实（Confirmed Findings）**：
  - 真实 Core 工作流下的无存储原生 `checkpoint -> unload -> load` 往返（覆盖 `created`、`paused`、`suspended`、不可序列化运行期对象、共享可变列表引用、`bindings` 重新注入、恢复后不自动执行、精确版本匹配及 `Codec` 零调用）全部验证通过。
  - 共享 `MemoryStorage` 的双 Host 跨实例交接（覆盖三种稳定状态、`StorageOptions(save_context=False)` 下的完整 `Context` 与跨字段共享引用恢复、终态手动 `unload` 释放与 `unload(save_checkpoint=True)` 拒绝保留结果、运行中及排队 `submit` 拒绝、旧 `watch` 正常结束与重载后重订阅、`weakref` + `gc.collect()` 对象释放、列表分页与创建时间排序不变）全部验证通过。
  - `progress_version` 校验（同进度 `CP1` / `CP2` 均可恢复、局部 `respond` 或继续执行或进入终态后旧快照拒绝恢复但仍可 `list_checkpoints` / `get_checkpoint`、多等待方与运行中 `respond` 单次递增、在先写入未完成等待与写入失败拒绝贴旧版本、同 ID 组合卸载期间禁止穿插控制与跨 ID 并行无阻塞、可信类型边界拦截）全部通过确定性测试验证。
- **未验证项与阶段边界风险（Unverified Items & Phase Boundaries）**：
  - **进程崩溃或写入失败后的未知外部副作用防护不在本阶段承诺范围内**：如 `PHASE4.1.3.md §4` 所述，`progress_version` 校验依据限于已成功保存至 `Storage` 的进度，不覆盖运行中进程非正常退出尚未落库的变化，也不提供外部副作用防重放保证。
  - **跨进程互斥锁、SQL `DatabaseStorage`、历史 Fork / 回退 / Replay、自动空闲释放及双通道实时 Event 持久化管线尚未接入**：按路线图分别属于 Phase 4.2、Phase 5 及后续扩展范围。
  - **外部真实 LLM Live 测试未运行**：Workspace 全量测试中 `autoagent-agent` 的 43 个 live 测试因未配置外部真实 API Key 按预期跳过。
- **可选改进与变更建议（Optional Improvements / Proposed Changes）**：
  - 无偏离已确认设计契约的变更建议。
