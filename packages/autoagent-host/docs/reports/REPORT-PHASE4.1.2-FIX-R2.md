# Phase 4.1.2 第二轮审查修复报告（R5 与死代码清理）

- **日期**：2026-12-31
- **分支**：`host`
- **审查依据**：`docs/reviews/PHASE4.1.2-REVIEW-R2.md`（审查提交 `fb30f2c`，文档基线 `eb744d1`）
- **状态**：R5 两条路径全部复现并修复，R1–R4 全部保留通过，待复审与正式验收

## 1. 复现结果与修复对比

在修改任何代码前，已按 `PHASE4.1.2-REVIEW-R2.md` 在本地通过公开 `Host` 接口完整复现两条路径：

| 复现场景 | 修复前实测表现（`fb30f2c`） | 修复后实测表现 |
| --- | --- | --- |
| **正常跨轮路径**（第 1 轮 `paused` 写入阻塞 -> 启动第 1 轮迟到 `wait` -> 第 2 轮 `submit` 至 `completed` -> 仅放行第 1 轮保存） | `pause` 与早期 `wait` 返回 `paused`，但在第 2 轮提交前已等待第 1 轮保存的 `wait` 返回了第 2 轮的 `completed`（此时底层 `Storage` 仍为 `paused`） | 第 1 轮的 `pause`、早期 `wait` 与迟到 `wait` 均返回第 1 轮隔离边界结果 `paused`（与 `Storage` 一致）；第 2 轮 `wait` 继续阻塞直至第 2 轮自身保存结束后才返回 `completed` |
| **错误跨轮路径**（第 1 轮 `completed` 写入阻塞 -> 启动第 1 轮 `wait` -> 第 2 轮 `submit` 被 Core 拒绝 -> 放行第 1 轮保存） | 原先等待第 1 轮成功保存的 `wait` 错误抛出了第 2 轮的 `InvocationControlError` | 第 1 轮 `wait` 正常返回第 1 轮 `completed` 结果；仅第 2 轮等待者收到 `InvocationControlError`（保留原始 traceback） |

## 2. 根因分析与具体修复方案

### 2.1 R5（P1）：单次后台执行的保存信号、边界快照与异常一致性（[host.py](../../src/autoagent/host/host.py)）

- **根因**：`fb30f2c` 在 `_InvocationEntry` 上仅将 `last_drive_save`（`Future[None]`）与 `drive_saves` 作为裸完成信号保存。当后台驱动协程已经退出而其边界写入尚未完成时，`wait` 进入 `task is None` 分支，在 `await asyncio.shield(pending_save)` 前仅绑定了保存信号，恢复后却重新从可变的 `entry.last_drive_error` 和 `entry.invocation.result`（实时 Live View）取值；同时 `task is not None` 异常分支在等待保存后也会读取可变的 `entry.last_drive_error`。由于下一轮 `submit` 可在保存等待期间合法启动并改写 `entry` 状态与 Core Live View，导致跨轮结果或异常串扰。
- **修复**：
  - 删除 `last_drive_save`、`drive_saves` 及 `_attach_drive_save`。
  - 引入单次后台提交专属的轻量 `_DriveOutcome(save_done, result, error, traceback, boundary_captured)`：
    - 每次配置了 `Storage` 的 `submit` 创建独立 `_DriveOutcome` 绑定至本次后台 `Task`；
    - `_drive_with_persistence` 在 `await entry.invocation.run()` 返回时直接保存 Core 发布的本轮隔离边界 `InvocationResult`（非后续会变化的 `invocation.result` Live View），或在抛出异常时保存本轮原始 `error` 与 `traceback`，并与本轮 `_DriveSession` 的 `save_done` 绑定；
    - 仅当 `outcome.save_done` 尚未完成时，将其暂存为 `entry.pending_outcome`，并在 `save_done` 完成回调（以及下一轮 `submit` 启动时）自动清空 `entry.pending_outcome`；`drive_outcomes[task]` 同样在任务及对应保存完成后自动弹出，绝不永久缓存历史结果；
    - `wait` 在 `task is None` 且存在未完成 `pending_outcome` 时先在局部变量锁定该 `outcome`，`await asyncio.shield(outcome.save_done)` 结束后直接返回 `outcome.result` 或重抛 `outcome.error.with_traceback(outcome.traceback)`，不再重读共享 `entry`；无未完成后台保存时保持原有空闲 `wait` 语义；`task is not None` 分支同样从绑定的本轮 `outcome` 读取保存信号与异常栈。

### 2.2 死代码清理：移除 `_WorkflowRegistry.keys_snapshot`（[registry.py](../../src/autoagent/host/registry.py)）

- 按审查建议删除已无任何生产调用的 `_WorkflowRegistry.keys_snapshot()` 方法。
- 将测试中检查空注册表的内部断言改为现有生产方法 `_registry.next_info() is None`，并在 4.1.1 R1 回归测试中改为断言 `not hasattr(_WorkflowRegistry, "keys_snapshot")` 与可观察的分页读取次数上限（[test_host.py](../../../tests/test_host.py)、[test_host_workflows_phase4_1_1.py](../../../tests/test_host_workflows_phase4_1_1.py)）。

## 3. 新增回归测试

在 [test_host_invocations_phase4_1_2.py](../../../tests/test_host_invocations_phase4_1_2.py) 新增两项专项回归测试（同时完整保留 R1–R4 全部回归测试）：

1. `test_r5_wait_isolates_boundary_result_and_save_signal_across_rounds`：
   - 覆盖审查给出的精确 `paused -> completed` 跨轮交错路径：验证第 1 轮两个 `wait` 与 `pause` 均返回第 1 轮隔离边界结果 `paused`（此时 `Storage` 为 `paused`），第 2 轮 `wait` 必须等到第 2 轮保存放行后才返回 `completed`，且完成后 `pending_outcome is None`、`drive_outcomes == {}`。
   - 同时覆盖 `suspended -> respond -> submit -> completed` 跨轮挂起边界快照隔离变体，确认第 1 轮 `wait` 返回的挂起集合不受第 2 轮回复与完成影响。
2. `test_r5_wait_for_succeeded_round_not_poisoned_by_next_round_error`：
   - 覆盖审查给出的 `completed` 保存阻塞期间再次 `submit` 触发 Core `InvocationControlError` 路径：验证第 1 轮等待者正常返回 `completed` 业务结果，仅第 2 轮等待者收到 `InvocationControlError`。

## 4. 验证命令与实际结果

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（105 passed） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（105 passed） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed） |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **通过**（926 passed） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1205 passed, 43 skipped） |
| 并发与分页重复稳定性（x5） | `for i in 1 2 3 4 5; do uv run --locked pytest -W error packages/autoagent-host/tests/test_host_invocations_phase4_1_2.py packages/autoagent-host/tests/test_host_workflows_phase4_1_1.py; done` | **通过**（连续 5 轮 26 passed） |
| Ruff Lint & Format | `uv run ruff check . && uv run ruff format --check .` | **通过**（All checks passed / 188 files already formatted） |
| Host 构建打包 & 空白检查 | `uv build --package autoagent-host && git diff --check` | **通过**（构建成功，无空白异常） |
