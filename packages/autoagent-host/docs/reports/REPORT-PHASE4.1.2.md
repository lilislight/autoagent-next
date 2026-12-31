# Phase 4.1.2 实施报告 — Invocation 生命周期持久化与统一查询

- **日期**：2026-12-31
- **分支**：`host`
- **设计基线**：`54e672c`（依据 `DESIGN.md §8.7`、`DECISIONS.md HD-021、HD-022`、`requirements/PHASE4.1.2.md`；前置修复提交 `0a91d9f` 已修复 `PHASE4.1.1-REVIEW.md` 的 R1 重叠分页问题）
- **状态**：实施与全量验证已完成，待独立审查与负责人正式验收

## 1. 实施范围与完成概况

严格依据 `PHASE4.1.2.md` 一次性完成 **A（创建与配置）**、**B（稳定边界与回复持久化）**、**C（统一列表与详情查询）** 三个实施步骤，复用 Phase 2 运行时控制模型与 Phase 3 独立数据层（`InvocationRecord`、`InvocationUpdate`、`StorageOptions`、`Codec`、`Storage`），未修改 `autoagent-core`、`autoagent-agent`、`uv.lock` 或已确认的设计/需求/决策/路线图文档。

### Step A — 创建与保存配置（§1）

1. **`create_invocation` 扩展 `storage_options`**：
   - 新增关键字参数 `storage_options: StorageOptions | None = None`（校验类型，默认使用独立的 `StorageOptions()`：保存 `Input`、`Outputs`、两类事件开关，`Context` 默认关闭，`bindings` 永不持久化）。
   - `storage=None` 时接受但忽略 `storage_options`，保留原生业务对象，创建、执行、控制及查询全程不触发 `Codec`，不创建历史副本或后台保存任务。
2. **先持久化后发布与并发预留隔离**：
   - 仅从当前本地注册表解析 `WorkflowIR`；通过 `_pending_invocations` 预留正在创建的 ID，显式 ID 在已驻留或正在创建时立即抛 `InvocationAlreadyExistsError`，等待 `storage.create_invocation` 期间不可通过执行/控制/观察接口操作该未发布实例。
   - 构造 Core `Invocation` 后取单一创建时间 `now`，直接复用 `InvocationRecord.from_result` 将 Host `_UNSET` 映射为 `Record.UNSET`，使原始 `input` 仅在创建时编码一次，完整保留 `NOT_SAVED`、`UNSET`、`None` 与实际编码值四态区分。
   - 直接调用 `await storage.create_invocation(record)`（不先查后写），由底层 `Storage` 原子拒绝历史重键（`StorageConflictError`）；失败或取消时在 `finally` 中释放预留，若等待期间 `Host.close()` 已启动则拒绝迟到发布。

### Step B — 稳定边界保存、去重、顺序与错误可见性（§2、§3）

1. **保存时机与零中间态写入**：
   - `created` 仅在创建时写入；`running`、`pausing`、`cancelling` 等中间状态以及排队/重复 `submit`、`wait`、`watch`、查询与 Core 拒绝的非法操作（`InvocationControlError`）均不触发写入。
   - 每个新的稳定边界（`paused`、`suspended`、`completed`、`failed`、`cancelled`）在取得 Core `InvocationResult` 后、让出事件循环前**同步调用一次 `InvocationUpdate.from_result`** 完成快照编码（不再重发 `input`），隔离后续业务对象原地修改。
   - `respond` 直接委托同步 `invocation.respond(responses)`：仅在成功后且当前处于 `paused` 或 `suspended` 稳定态时同步编码 `encode_suspensions(...)` 并局部更新 `suspensions` 与 `updated_at`（全部回复清空时显式写入空元组 `()`，不主动驱动或推断下一状态）；`running` / `pausing` 下的成功回复不单独写库，留由下一稳定边界统一保存。
2. **边界去重、共享完成信号与同 ID 串行 / 跨 ID 并行**：
   - 基于 Core 每个边界生成的唯一公开 `InvocationResult` 实例身份（不访问 Core 私有字段、不按状态字符串去重、不轮询 `watch` 或开启 `RuntimeEvent`），既保证连续两次 `suspended` 均被独立编码保存，又使同一边界的主驱动（前台 `run`、后台 `submit` 或启动新驱动的 `resume`）与加入已有驱动的 `resume` / `pause` / `cancel` 共享同一次编码与同一个保存完成信号。
   - 覆盖无驱动下的直接 `pause` / `cancel`、调用方取消引发的 `cancelled` 终态异常路径（保留原始异常、取消及 traceback）以及 `Host.close()` 触发的实际运行中取消。
   - 后台 `submit` 的驱动 Task 与保存 Task 解耦：无人调用 `wait` 时后台仍自动完成边界保存；正常调用 `wait` 的等待方在该次保存尝试结束后返回且不重复写入；外部取消等待方通过 `asyncio.shield` 隔离，绝不取消共享驱动或共有保存。
   - 每个驻留 `_InvocationEntry` 通过轻量 `save_tail` 链按同一 `invocation_id` 的发生顺序串行调用 `storage.update_invocation`（含 `respond` 局部更新），跨 Core 执行期间不持有写锁，不同 `invocation_id` 完全并行写入，不建立第二套全局写入队列或完整历史缓存。
3. **保存失败隔离与结构化错误摘要**：
   - 执行或回复已在 Core 生效后，若 `Codec.encode` 或 `storage.update_invocation` 抛出异常，不掩盖业务 `InvocationResult`、原生异常或已接受的回复；记录带结构化字段的 `WARNING` 日志，并在驻留条目上维护轻量的 `InvocationSaveError(operation, timestamp, error_type, message)`（不含 traceback 对象或业务载荷）。
   - 仅当后续**完整边界更新（`operation="boundary"`）**成功时清除 `last_save_error`；局部 `respond` 更新成功不清除先前的完整边界保存失败；错误标记仅限驻留态。存储读取失败在 `list_invocations` / `get_invocation` 中原样向上传播。

### Step C — 统一应用查询（§4）

1. **`list_invocations` 合并分页与驻留遮蔽**：
   - 签名升级为 `await host.list_invocations(*, workflow_id=None, status=None, resident=None, limit=50, cursor=None) -> Page[InvocationInfo]`。
   - `InvocationInfo` 在原有 8 个轻量字段基础上新增 `error_count: int` 与 `resident: bool`。
   - 驻留表维护有序索引 `(created_at, invocation_id)`，按 `(created_at DESC, invocation_id DESC)` 与 `storage.list_invocations` 摘要流执行双路头项同步归并（吸取 `PHASE4.1.1-REVIEW.md` R1 经验：重叠项同步双路推进，首屏最多读取 1–2 页摘要，全程翻页读取次数随页数线性增长，不加载正文、不调用 `Codec`）。
   - **先确定驻留优先级再按 `status` 筛选**：即使驻留项当前状态（如 `running`）不符合筛选条件（如 `status="suspended"`），也会遮蔽该 ID 在 `Storage` 中的旧状态记录，避免已恢复运行的任务重新出现在挂起筛选列表中。
   - `resident=True` 仅查驻留且零次访问 `Storage`；`resident=False` 排除驻留项（`storage=None` 时返回空页）；使用不透明 `"host_inv"` 游标校验过滤条件一致性，末页 `next_cursor=None`。
2. **`get_invocation` 统一详情与历史 `json_view` 投影**：
   - 签名升级为 `await host.get_invocation(invocation_id, *, include_data=False) -> InvocationDetail`。`InvocationDetail` 继承 `InvocationInfo`，保留全部摘要字段访问，并附带 `last_save_error: InvocationSaveError | None` 与 `data: InvocationDataView | None`。
   - 驻留优先：驻留且 `include_data=False` 时不读取 `Storage`、不调用 `Codec`；`include_data=True` 时仅读取已保存的 `InvocationRecord`（无存储或无历史记录时 `data=None`，绝不临时编码实时驻留对象），顶层 `status` / `updated_at` 反映实时状态，`data.status` / `data.updated_at` 反映最近保存边界，不拼接不同时间点的业务字段。
   - `InvocationDataView` 包含 `status`、`updated_at`、`entry`、`storage_options`、`input` / `input_state`、`outputs` / `outputs_state`、`context` / `context_state`、`suspensions`、`errors`；业务字段经 `Codec.json_view` 投影并与内部存储深拷贝隔离，不自动 `decode` 业务类，通过 `FieldValueState`（`"not_saved" | "unset" | "null" | "value"`）表达四态而不将内部哨兵泄露到 JSON 中。
   - `get_result`、`watch`、`wait` 及全部执行控制接口严格仅面向驻留实例，纯历史 ID 访问抛 `InvocationNotFoundError`。

## 2. 公开 API 与兼容性变更清单

| 接口 / 类型 | 变更前（Phase 4.1.1） | 变更后（Phase 4.1.2） | 兼容性说明 |
| --- | --- | --- | --- |
| `Host.create_invocation` | `(workflow_id, *, version=None, invocation_id=None, input=..., context=None, entry=None, bindings=None) -> str` | 新增可选关键字 `storage_options: StorageOptions \| None = None` | 向后兼容（纯关键字可选参数） |
| `InvocationInfo` | 8 字段（`invocation_id`, `workflow_id`, `workflow_version`, `status`, `has_active_drive`, `suspension_count`, `created_at`, `updated_at`） | 10 字段（新增 `error_count: int`、`resident: bool`） | **破坏性结构扩展**：补充错误计数与驻留标记 |
| `Host.list_invocations` | `(*, workflow_id=None, status=None) -> list[InvocationInfo]`（按创建升序返回列表） | `(*, workflow_id=None, status=None, resident=None, limit=50, cursor=None) -> Page[InvocationInfo]`（按 `(created_at DESC, invocation_id DESC)` 分页） | **破坏性返回类型与排序变更**：由 `list` 改为 `Page`（通过 `.items` 与 `.next_cursor` 访问），已同步更新测试 |
| `Host.get_invocation` | `(invocation_id) -> InvocationInfo` | `(invocation_id, *, include_data=False) -> InvocationDetail` | `InvocationDetail` 继承 `InvocationInfo`，既有属性读取与 `isinstance(..., InvocationInfo)` 完全兼容 |
| 新增公开类型导出 | — | `InvocationDetail`、`InvocationDataView`、`InvocationSaveError`、`FieldValueState` | 顶层 `autoagent.host` 导出，供类型标注与详情消费使用 |

## 3. 验证命令与实际结果

所有验证命令均在仓库根目录通过 `uv` 实际执行：

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（98 passed in 1.20s） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（98 passed in 1.18s） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed in 0.25s） |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **通过**（926 passed in 5.26s） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1198 passed, 43 skipped in 11.05s；43 个 skip 为 `autoagent-agent` 需外部真实 API Key 的既有 live 测试） |
| 并发与分页重复稳定性（x5） | `for i in 1 2 3 4 5; do uv run --locked pytest -W error packages/autoagent-host/tests/test_host_invocations_phase4_1_2.py packages/autoagent-host/tests/test_host_workflows_phase4_1_1.py; done` | **通过**（连续 5 轮 19 passed） |
| Ruff Lint 检查 | `uv run ruff check .` | **通过**（All checks passed!） |
| Ruff Format 检查 | `uv run ruff format --check .` | **通过**（188 files already formatted） |
| Host 构建打包 | `uv build --package autoagent-host` | **通过**（成功构建 `autoagent_host-0.1.0.tar.gz` 与 `autoagent_host-0.1.0-py3-none-any.whl`） |
| Git 空白与补丁检查 | `git diff --check` | **通过**（无输出，0 退出码） |

## 4. 结论分类（已确认事实、未验证项与后续边界）

- **已确认事实（Confirmed Findings）**：
  - `PHASE4.1.1-REVIEW.md` 中的 R1 重叠分页重复扫描问题已在独立前置提交 `0a91d9f` 中修复（`w000..w099` 全重叠、`limit=5` 场景下首屏 `storage.list_workflows` 调用由 20 次降至 1 次，20 页总调用由 210 次降至 20 次），且 `Host.list_invocations` 采用了同等线性复杂度的双路降序头项合并机制（60 条全重叠驻留+历史记录、`limit=5`、12 页总调用 12 次）。
  - Step A（创建配置、四态保存、单次 `input` 编码、并发同 ID 预留、历史重键冲突、失败/关闭隔离）、Step B（稳定边界单次同步编码、多等待方共享保存、连续 `suspended` 不漏存、稳定态 `respond` 局部更新、同 ID 串行与跨 ID 并行、保存失败日志与驻留错误摘要生命周期）及 Step C（驻留遮蔽旧历史状态、同时间倒序破平、`include_data` 实时与保存边界分离、`json_view` 投影隔离、纯历史不可控制）全部通过确定性测试验证。
- **未验证项与阶段边界风险（Unverified Items & Phase Boundaries）**：
  - **`Checkpoint` 保存、驻留 `unload / load` 及自动释放尚未接入**：按路线图属于后续 Phase 4.1.3 范围，当前终态 Invocation 仍沿用 Phase 2 驻留至 `Host.close()` 的策略，挂起与暂停不自动生成 `CheckpointRecord`。
  - **统一存储失败外部订阅/回调通知机制尚未提供**：当前按 Phase 4.1.2 §3.6 通过结构化日志与驻留 `InvocationDetail.last_save_error` 暴露最近一次保存失败摘要；跨组件统一失败通知与并发卸载协调留待 Phase 4.1.4。
  - **真实 SQL 数据库后端（`DatabaseStorage`）与双通道实时 Event 采集管线尚未接入**：分别属于 Phase 4.2 与 Phase 5 范围；`StorageOptions` 中的 `save_runtime_events` / `save_user_events` 当前已随 `InvocationRecord` 持久化保留，待 Phase 5 消费。
  - **外部真实 LLM Live 测试未运行**：Workspace 全量测试中 `autoagent-agent` 的 43 个 live 测试因未配置外部真实 API Key 按预期跳过。
- **可选改进与变更建议（Optional Improvements / Proposed Changes）**：
  - 无偏离已确认设计契约的变更建议。
