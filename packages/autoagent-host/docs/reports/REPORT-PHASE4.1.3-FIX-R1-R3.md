# Phase 4.1.3 首轮审查修复报告（R1–R3）

- **日期**：2027-01-02
- **分支**：`host`
- **审查基线**：`7fec635`（对应实现 `9f9bedc` 与审查文档 `docs/reviews/PHASE4.1.3-REVIEW.md`）
- **状态**：R1–R3 全部复现、修复并完成回归与全量验证，待复审与正式验收

## 1. 复现记录（修复前基线 `7fec635`）

在实施修复前，按 `PHASE4.1.3-REVIEW.md` 的步骤在基线 `7fec635` 上逐项独立复现，全部命中预期故障：

| 问题 | 复现步骤摘要 | 修复前实测结果 |
| --- | --- | --- |
| **R1（P1）** | `create_invocation` 后令边界 `update_invocation` 失败，恢复写入后 `respond` 回复两个挂起之一，随后普通 `unload` 并查询历史详情 | 历史记录被拼成 `status='created'`, `suspension_count=1`, `progress_version=2`, `last_save_error=None`（Core 中从未存在过的状态） |
| **R2（P2）** | `get_invocation(key, include_data=True)` 阻塞于 `storage.get_invocation`，期间执行 `unload`（及同 ID 重新 `load`）后放行 | 两种路径均抛出 `InvocationControlError: Cannot read the result of an unloaded invocation.` |
| **R3（P2）** | 无 Storage 场景下 `submit` + `pause` 到达 `paused` 后 `pausing.cancel()` 紧接 `unload(key)` 再 `await pausing` | 未传播原生 `CancelledError`，异常分支访问已卸载 `entry.invocation.result` 抛出 `InvocationControlError` |

## 2. 根因分析与修复方案

本次仅修改 [host.py](file:///home/chengqian/projects/autoagent/autoagent-next-host/packages/autoagent-host/src/autoagent/host/host.py) 及相关测试，未修改 `autoagent-core`、公开 API 契约或已确认的设计/需求/决策/审查文档。

### 2.1 R1（P1）— 局部回复依赖所属完整边界已成功持久化

- **根因**：`Host.respond` 的局部更新（`suspensions`、`updated_at`、`progress_version`）未校验其所属完整边界是否已在 `Storage` 成功写入；当完整边界写入失败、后续恢复存储后执行 `respond` 时，局部更新被直接打到旧的 `created` 或上一轮 `suspended` 记录上，拼出状态、输出、挂起集合与版本号不一致的伪历史。
- **修复**：
  - 在 `Host.respond` 中同步捕获该次回复所属的边界版本 `required_boundary_version = entry.boundary_version`（而非等待时可能已推进的实时版本）。
  - 若在先写入已结束（`save_tail` 为 `None` 或已完成）且 `entry.persisted_boundary_version != required_boundary_version`，直接跳过本次局部持久化（避免无意义的编码与落库）；若在先写入仍在进行，则携带 `required_boundary_version` 排入 `_enqueue_ordered_save`。
  - 在 `_run_ordered_save` 等待 `prev_tail` 完成后、执行 `storage.update_invocation` 前再次核对 `entry.persisted_boundary_version == required_boundary_version`；若所属完整边界未成功落库，直接返回，保持上一次完整历史与驻留 `last_save_error` 不变，继续拒绝 `save_checkpoint` 与 `unload(save_checkpoint=True)`，直到后续完整边界保存成功恢复一致性。
  - 既不回滚 Core 已接受的回复，也不禁止普通 `unload(save_checkpoint=False)` 或自动重试业务执行。
- **既有测试对齐说明**：`test_host_invocations_phase4_1_2.py` 中 `test_step_b_save_error_isolation_logging_partial_preservation_and_clear` 原步骤 3 在边界已失败的同一 `inv_id` 上断言后续 `respond` 触发 `StorageError` 并覆写 `last_save_error.operation == "respond"`。该断言依赖修复前局部回复仍强写旧行的行为；现调整为在 `err-inv` 上继续验证 R1 历史一致性与错误保留，并另用边界已落库的 `inv_resp_err` 完整保留「`respond` 期间存储失败记录 `operation="respond"` 且不丢失已接受回复」的 4.1.2 行为覆盖。

### 2.2 R2（P2）— `get_invocation` 在 `await` 后重解析当前驻留项并消除重复分支

- **根因**：`Host.get_invocation` 在 `await self._storage.get_invocation(...)` 之前将驻留路径与历史路径分叉，驻留路径恢复后仅校验 Host 运行态，未核对旧 `entry` 是否已卸载或已被同 ID 新实例替换，继续调用已卸载 `entry.to_detail(...)`。
- **修复**：
  - 合并驻留含数据路径与非驻留历史路径：仅在驻留且 `not include_data or self._storage is None` 时零 `await` 直接返回；其余需要查询 `Storage` 的路径统一 `await self._storage.get_invocation(inv_id)` -> `_require_running("get_invocation")` -> 重新查询 `current_entry = self._invocations.get(inv_id)`。
  - 若 `current_entry is not None`，基于当前驻留实例返回 `current_entry.to_detail(data=data_view)`（同时覆盖「卸载后同 ID 重新 `load`」与「纯历史查询期间被 `load`」两种对称路径，且 `include_data=False` 时不调用 `Codec.json_view`）；若已卸载则基于 `record` 投影 `resident=False` 历史详情；若 `record is None` 则抛 `InvocationNotFoundError`；真实存储异常原样传播，不加任何查询锁。

### 2.3 R3（P2）— `_execute_boundary_op` 避免旧等待者操作已移除或已结算的实例

- **根因**：`_execute_boundary_op` 在 `except BaseException:` 分支中无条件读取 `entry.invocation.result`，当暂停等待者取消与 `unload` 交错时，触发 `InvocationControlError("Cannot read the result of an unloaded invocation.")` 覆盖原始 `CancelledError`；同样地，若等待者唤醒时原 `entry` 已被卸载甚至被同 ID 重载，继续执行边界捕获可能污染新实例。
- **修复**：
  - 在 `_execute_boundary_op` 的异常分支中，若 `self._invocations.get(entry.invocation.id) is not entry`（原 `entry` 已卸载或已被同 ID 新实例替代）或 `target_session` 已完成边界捕获（`target_session.captured`），仅完成本 `own_session.done`（如有）并直接原样 `raise`，不再访问已卸载的 Core `result` 或触发保存；对仍在驻留且尚未捕获终态边界的活跃前台取消，保留原有的终态持久化路径。
  - 在正常返回分支中，若 `self._invocations.get(entry.invocation.id) is not entry`，直接返回原 `result`，避免迟到唤醒的旧等待者对已卸载/重载的同 ID 实例重复保存或篡改进度版本。

## 3. 新增回归测试

在 [test_host_checkpoints_phase4_1_3.py](file:///home/chengqian/projects/autoagent/autoagent-next-host/packages/autoagent-host/tests/test_host_checkpoints_phase4_1_3.py) 中新增 3 组确定性回归测试（全部带有界超时 `TEST_TIMEOUT` 与 `asyncio.Event` 精确同步）：

1. `test_r1_partial_respond_preserves_history_consistency_across_failed_boundaries`：
   - 覆盖上一次一致历史分别为 `created`（`pv=0`）与 `suspended`（`pv=1`，带独立挂起 ID 与输出）两种场景；核对局部回复后历史状态、挂起 ID、输出、版本号、`last_save_error` 及普通 `unload` 后的历史一致性。
   - 覆盖完整边界写入尚在阻塞进行中即收到 `respond` 的「边界最终成功」与「边界最终失败」两条路径，以及后续完整边界成功写入后恢复一致性与快照可恢复性。
2. `test_r2_get_invocation_across_unload_reload_and_symmetric_load`：
   - 覆盖驻留 `get_invocation(include_data=True)` 跨 `unload` 与跨 `unload + load` 两条路径；覆盖纯历史 `get_invocation(include_data=False / True)` 期间 `load` 的对称路径（验证 `include_data=False` 不触发 `json_view`）；验证真实 `StorageError` 不被掩盖。
3. `test_r3_unload_interleaved_with_cancelled_and_completed_pause_waiters`：
   - 连续 3 轮复现验证无 Storage 场景下 `pausing.cancel()` + `unload` 原生传播 `CancelledError`；覆盖启用 Storage 下 `unload(save_checkpoint=True)` + 同 ID 立即 `load` 时「等待者被取消」与「等待者未取消迟到唤醒」两种场景均不重复保存、不改变新实例 `progress_version`；回归验证活跃前台 `run` 被取消时仍持久化 `cancelled` 终态。

## 4. 验证命令与实际结果

所有验证命令均在仓库根目录通过 `uv` 实际执行：

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（116 passed in 2.51s） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（116 passed in 3.62s） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed in 0.34s） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1216 passed, 43 skipped in 21.43s；含 `autoagent-core` 926 项；43 个 skip 为 `autoagent-agent` 需外部真实 API Key 的既有 live 测试） |
| Ruff Lint 检查 | `uv run ruff check .` | **通过**（All checks passed!） |
| Ruff Format 检查 | `uv run ruff format --check .` | **通过**（189 files already formatted） |
| Host 构建打包 | `uv build --package autoagent-host` | **通过**（成功构建 `autoagent_host-0.1.0.tar.gz` 与 `autoagent_host-0.1.0-py3-none-any.whl`） |
| Git 空白与补丁检查 | `git diff --check` | **通过**（无输出，0 退出码） |

## 5. 结论分类（已确认事实、未验证项与边界说明）

- **已确认事实（Confirmed Findings）**：
  - R1、R2、R3 均在修复前于 `7fec635` 独立复现，修复后全部通过确定性回归测试与全量套件验证。
  - R2 修复同时合并了 `Host.get_invocation` 中重复的 `Storage` 读取与投影路径，净减少分支冗余。
- **未验证项与边界说明（Unverified Items & Phase Boundaries）**：
  - `PHASE4.1.3.md §4` 规定的未落库进度可见性边界不变（进程崩溃或写入失败后历史仍指向最后一次成功保存的完整边界，不承诺跨进程外部副作用防重放）。
  - Workspace 中 `autoagent-agent` 的 43 个 live 测试因未配置外部真实 API Key 按预期跳过。
- **可选改进与变更建议（Optional Improvements / Proposed Changes）**：
  - 无偏离已确认设计契约的变更建议。
