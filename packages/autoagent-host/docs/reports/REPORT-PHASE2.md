# AutoAgent Host — Phase 2（进程内 Host 运行时闭环）实现与验证报告

## 1. 背景与依据

- **开发分支与基线**：`host@6c53ba3`
- **需求与设计依据**：[PHASE2.md](../requirements/PHASE2.md)、[DESIGN.md §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[DECISIONS.md（HD-011、HD-012）](../DECISIONS.md)、根 `AGENTS.md`。
- **文档与范围约束**：本次实现严格遵守 Phase 2 范围与 Coding Agent 权限，仅修改 `packages/autoagent-host` 代码与测试并产出本报告；未修改 `packages/autoagent-core` 或已确认的设计/决策/路线图/需求文档；未提前引入 Event 订阅、`Codec`、`Storage`、`checkpoint/unload/load` 或 `HostInvocation` 句柄。

## 2. 实际改动清单

| 文件 | 变更 | 说明 |
| --- | --- | --- |
| `packages/autoagent-host/src/autoagent/host/errors.py` | 修改 | 扩展 `WorkflowNotFoundError` 支持 `version: str \| None = None`（单版本缺失场景）；新增 `HostStateError`、`AmbiguousWorkflowVersionError`、`InvocationAlreadyExistsError`、`InvocationNotFoundError`（均继承 `HostError`）。 |
| `packages/autoagent-host/src/autoagent/host/registry.py` | 修改 | 保持 Phase 1 公开 API 零变化，仅抽取内部私有方法 `_prepare_registration`、`_register_batch`（支持初始批次原子校验与整批发布，失败零污染外部 Registry）和 `_resolve_ir`（支持显式版本精确查找、单版本省略自动解析、多版本歧义抛 `AmbiguousWorkflowVersionError`）。 |
| `packages/autoagent-host/src/autoagent/host/host.py` | 新增 | 实现 `Host` 与轻量冻结摘要 `InvocationInfo`（仅含 8 个元数据字段）以及受托管的观察迭代器 `_HostWatch`。 |
| `packages/autoagent-host/src/autoagent/host/__init__.py` | 修改 | 导出 `Host`、`InvocationInfo`、`HostStateError`、`AmbiguousWorkflowVersionError`、`InvocationAlreadyExistsError`、`InvocationNotFoundError`。 |
| `packages/autoagent-host/tests/test_host.py` | 新增 | 新增 16 项行为测试，覆盖 `PHASE2.md §9` 全部 8 大验收场景与非范围边界。 |

## 3. 核心实现机制摘要

1. **生命周期与全异步边界（HD-011）**：
   - 构造 `Host(workflows=(), *, registry=None, bindings=None)` 不要求运行中的 Event Loop；校验并浅拷贝顶层 `bindings`（值原样借用）。
   - 提供只读属性 `registry`、`started`、`running`、`closed` 及同步入口 `watch(invocation_id)`；所有注册、创建、驱动、等待、控制（含 `respond`）与查询接口均为 `async def`。
   - `start()` 绑定当前 Event Loop（通过 `weakref.ref` 持有）并经 `WorkflowRegistry._register_batch` 原子发布初始工作流；禁止重复启动与关闭后重启；全部入口、Watch 迭代及 `close()` 均校验生命周期状态与 Event Loop 归属，异常直接抛 `HostStateError` 且零副作用。
2. **单一托管驱动槽位、受理与运行中审批（HD-012）**：
   - 前后台（`run`、`resume`、`launch`）共用单一受托管 `asyncio.Task[InvocationResult]` 槽位。通过 Python 3.12 `asyncio.Task(..., eager_start=True)` 推进到 Core 同步准入边界，确定性地在 Core 实际受理启动/响应后返回，不依赖固定次数 `sleep(0)` 让步；非法状态、空映射、未知或重复 `SuspensionID` 等准入错误在调用处原样传播且不污染槽位或 `last_drive_error`。
   - 已有活跃驱动时调用 `resume(id, responses)` / `launch(id, responses=batch)`，直接交由 Core 原子 `resume` 裁决并提交响应，不覆盖或中断原驱动槽位；`launch` 受理后立即返回，`resume` 等待原驱动边界。
   - 外层等待统一使用 `asyncio.shield(task)` 隔离取消；驱动结束回调始终检索 `task.exception()`（消除未检索 Task 异常警告），清零槽位并刷新 Unix epoch 微秒时间戳 `updated_at`，若存在驱动异常则记录供后续 `wait(id)` 重抛直至下一次驱动受理或 `close()`；`get_result(id)` 始终直接读取 Core `invocation.result`。
3. **受管 `watch` 与优雅关闭（HD-012）**：
   - `_HostWatch` 同步校验 Host 状态/Loop 与目标存在，关闭单个观察仅释放该订阅；`Host.close()` 幂等且并发关闭者共同等待同一次清理。
   - 关闭流程进入 `CLOSING` 即拒绝新操作；先唤醒并结束所有存量 Watch（含尚未首次取值及正阻塞在 `created/paused/suspended` 上的迭代器，以 `StopAsyncIteration` 正常结束且不取消消费者 Task）；随后对处于 `running/pausing` 的活跃驱动发起 Core `cancel()`，对已在 `cancelling` 的仅等待收尾，等待全部受管驱动与 Operator 清理完成后释放驻留表、驱动、观察、异常记录与默认 `bindings` 引用；无活跃驱动的 `created/paused/suspended` 保持原状态不被强行取消。

## 4. 验证命令与实际结果

环境：Linux，仓库 `.venv`（Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0）。

| 检查项 | 命令 | 实际结果 |
| --- | --- | --- |
| Ruff Lint（全仓） | `uv run ruff check .` | **通过**（`All checks passed!`） |
| Ruff Format（Host 包） | `uv run ruff format --check packages/autoagent-host` | **通过**（`21 files already formatted`） |
| Host 包测试 | `uv run pytest packages/autoagent-host/tests` | **38 passed in 0.38s**（原有 22 项 + 新增 16 项） |
| Host 隔离包测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest packages/autoagent-host/tests` | **38 passed in 0.39s** |
| Workspace 全量测试 | `uv run pytest` | **925 passed in 5.21s**（`autoagent-core` 887 项 + `autoagent-host` 38 项） |
| Package 构建 | `uv build --package autoagent-host` | **通过**（成功构建 `dist/autoagent_host-0.1.0.tar.gz` 与 `dist/autoagent_host-0.1.0-py3-none-any.whl`） |

## 5. 未执行项与已确认现象披露

- **全仓 `uv run ruff format --check .` 说明**：运行该命令时报告 `packages/autoagent-core/docs/` 下 10 个既有 Markdown 文件的代码块格式差异（`autoagent-core` 历史文档，非本次改动）；按约束未修改 `autoagent-core` 文件，已通过 `uv run ruff format --check packages/autoagent-host` 验证 Host 包 21 个文件全部符合格式要求。
- **未执行项**：跨平台（Windows/macOS）CI 与性能基准（Phase 2 无性能验收门禁，Event/高频基准归入 Phase 5）；本实现尚未经独立 Review 与负责人正式验收。
