# Phase 4.1.3 第二轮审查修复报告（R4）

- **日期**：2027-01-02
- **分支**：`host`
- **审查基线**：`bb11263`（对应实现 `b15308f` 与审查文档 `docs/reviews/PHASE4.1.3-REVIEW-R2.md`）
- **状态**：R4 已复现、最小修复并完成全量验证，待复验与正式验收

## 1. 复现与根因

- **修复前复现（基线 `bb11263`）**：构造单异步节点工作流，通过 `_ControllableStorage` 阻塞 `update_invocation` 并临时注入 Core `_settle_slot` 抛出 `RuntimeError("r4-boom")`。启动前台 `run` 与加入同轮驱动的 `pause` 后放行节点，在存储写入阻塞期间事件循环空转 5 轮，实测：`run_done=False`、`pause_done=True`（已提前抛出 `RuntimeError('r4-boom')`）、存储历史仍为 `status='created'`。
- **根因**：`Host._execute_boundary_op` 在 `except BaseException:` 分支中，将 `self._invocations.get(entry.invocation.id) is not entry` 与 `target_session.captured` 合并为同一直接 `raise` 条件；当同轮驱动发生共享边界异常、首个唤醒方（`run`）置位 `target_session.captured = True` 并正在等待 `storage.update_invocation` 完成时，第二个唤醒方（`pause`）因见到 `captured == True` 跳过对 `target_session.done` 的等待而提前抛错。

## 2. 修复内容

仅修改 [host.py](file:///home/chengqian/projects/autoagent/autoagent-next-host/packages/autoagent-host/src/autoagent/host/host.py) 中 `_execute_boundary_op` 的异常分支（未修改 Core、公开契约或其他方法）：

- 保持原实例已移除或被同 ID 替换（`self._invocations.get(entry.invocation.id) is not entry`）的快速退出与 R3 隔离行为，绝不读取已卸载实例的 `result`。
- 当实例仍为当前驻留项且 `target_session.captured` 为真时，通过 `isinstance(exc, asyncio.CancelledError) and current_task is not None and current_task.cancelling() > 0` 区分**调用方自身外部取消**与 **Core 共享边界异常**：
  - 调用方自身取消：立即重抛 `CancelledError`，不等待且不取消共有保存。
  - Core 共享边界异常：复用原有 `target_session.done` 执行 `await asyncio.shield(target_session.done)`，待同轮单次保存尝试结束后再传播原始异常，不重复捕获或二次写库；外部若在等待期间取消该等待者，`asyncio.shield` 仅取消该等待者本身而不影响共有保存或其他等待者。

## 3. 新增回归测试

在 [test_host_checkpoints_phase4_1_3.py](file:///home/chengqian/projects/autoagent/autoagent-next-host/packages/autoagent-host/tests/test_host_checkpoints_phase4_1_3.py) 中新增 `test_r4_shared_failing_boundary_waiters_share_save_signal_and_cancel_isolation`（全部带有界超时并在 `finally` 中恢复 `_settle_slot` 与解除阻塞门）：

- 连续 3 轮验证共享失败边界阻塞期间 `run` 与 `pause` 均未结束、历史仍为 `created`；放行后两者均传播同一原始 `RuntimeError` 实例，且 `storage.update_invocation_calls == 1`、最终历史 `status == "failed"`、`progress_version == 1`。
- 另测阻塞期间取消 `pause` 等待者：`pause` 及时传播 `CancelledError`，不取消共有保存或 `run`，放行后单次保存正常完成并向 `run` 传播原始 `RuntimeError`。

## 4. 验证命令与实际结果

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（117 passed in 1.30s） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（117 passed in 1.32s） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed in 0.25s） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1217 passed, 43 skipped in 11.94s；含 `autoagent-core` 926 项；43 个 skip 为需外部真实 API Key 的既有 live 测试） |
| Ruff Lint & Format | `uv run ruff check . && uv run ruff format --check .` | **通过**（All checks passed / 189 files already formatted） |
| Host 构建打包 | `uv build --package autoagent-host` | **通过**（成功构建 sdist 与 wheel） |
| Git 补丁检查 | `git diff --check` | **通过**（无输出，0 退出码） |

## 5. 结论分类

- **已确认事实**：R4 复现与修复已通过确定性回归验证，R1–R3 及 Phase 2–4.1.3 既有测试全部保持通过。
- **未验证项**：Workspace 中 `autoagent-agent` 的 43 个 live 测试因未配置外部真实 API Key 按预期跳过。
- **变更建议**：无。
