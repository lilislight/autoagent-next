# Phase 4.1.2 审查修复报告（R1–R4）

- **日期**：2026-12-31
- **分支**：`host`
- **审查依据**：`docs/reviews/PHASE4.1.2-REVIEW.md`（审查代码基线 `dcdc511`，文档基线 `ba7ffaa`）
- **状态**：R1–R4 全部复现、修复并完成验证，待复审与正式验收

## 1. 复现与修复总览

本次严格遵守“先复现、再从根因修复、不修改 Core / 公开契约 / 已确认设计文档”的要求，一次性解决审查指出的 2 个 P1（R1、R3）与 2 个 P2（R2、R4）问题，并清理了基于 `last_boundary_result` 身份去重、关闭时无差别补写终态以及回显原始异常文本的冗余逻辑。

| 编号 | 级别 | 问题摘要 | 修复前实测复现结果 | 修复后实测结果 |
| --- | --- | --- | --- | --- |
| **R1** | P1 | 旧边界等待者迟到唤醒时覆盖后续新终态，且 `close()` 补写终态掩盖错误 | `updates=['paused', 'cancelled', 'paused']`（Core 为 `cancelled`，存储被覆盖回 `paused`；`close()` 后又追加第 4 次 `'cancelled'`） | 退出前后均为 `updates=['paused', 'cancelled']`（恰好 2 次更新，Core 与存储均为 `'cancelled'`，关闭不补写） |
| **R2** | P2 | `list_workflows` / `list_invocations` 跨 `await` 持有可变列表下标且未二次校验生命周期 | 查询阻塞期间注册 `a` 返回 `[('a', False), ('b', True), ('b', True), ('c', False)]`；阻塞期间关闭抛 `IndexError` | 查询阻塞期间注册 `a` 返回 `[('a', True), ('b', True), ('c', True)]`；关闭期间恢复抛 `HostStateError`；`list_invocations` / `get_invocation` 同步加固 |
| **R3** | P1 | 保存失败将异常原文中的业务载荷 / SQL 参数写入日志与 `last_save_error.message` | `ValueError("user_input=SECRET_123")` 原文同时出现在 WARNING 日志与 `detail.last_save_error.message` | 使用受控 `(operation, stage, error_type)` 生成摘要，日志正文、结构化字段及公开详情均不含 `SECRET_123` / `SECRET_456` |
| **R4** | P2 | `_run_ordered_save` 任务创建失败掩盖已生效的 Core 结果并产生未等待协程告警 | Core 已 `completed`，但 `host.run` 抛出 `RuntimeError("task factory boom")` 且产生 `coroutine ... was never awaited` | `coro.close()` 立即释放未调度协程并按保存失败记录 `last_save_error`，业务结果、已接受回复及原始 Core 异常原样保留，`-W error` 下零告警 |

## 2. 根因分析与具体修复方案

### 2.1 R1（P1）：驱动会话所有权与共享边界信号（[host.py](../../src/autoagent/host/host.py)）

- **根因**：`dcdc511` 仅在 `_InvocationEntry` 上保存单个 `last_boundary_result` 做对象身份比较，未区分“发起驱动 / 加入当前驱动的等待者”与“无驱动下的独立状态迁移”。当 `submit` / `run` 主驱动先完成 `paused` 边界，另一观察协程立刻发起无驱动 `cancel` 将 `last_boundary_result` 推进到 `cancelled` 后，原先加入第一次驱动的 `pause` 等待者才恢复执行，把旧 `paused` 结果误判为新边界再次入队，覆盖了 `cancelled`；同时 `_perform_close` 在退出时遍历全部终态条目调用 `_capture_boundary`，掩盖了已结束任务的持久化不一致。
- **修复**：
  - 删除 `last_boundary_result`、`last_boundary_save`、`_capture_exception_boundary` 以及 `_perform_close` 中对全部终态条目的无差别补写循环（既不比较状态字符串，也不缓存历史结果列表）。
  - 引入轻量 `_DriveSession(done: Future[None], captured: bool = False)` 并挂载于 `entry.active_session`：
    - 发起新驱动的 `run`、后台 `_drive_with_persistence` 及无活跃会话时的 `resume` 建立本次驱动专属的 `_DriveSession`；
    - 驱动运行期间加入的 `resume`、`pause`、`cancel`（以及 `Host.close()` 中对 `running` / `pausing` / `cancelling` 活跃任务发起的取消或收尾等待）绑定该 `joined_session`；
    - 同一 `_DriveSession` 仅由首个到达边界的参与者调用一次 `_capture_new_boundary`（`session.captured = True` 并立即解绑 `entry.active_session`），其余迟到唤醒的同会话等待者只等待 `session.done` 完成信号，绝不会再次编码或写库；
    - 无活跃会话时直接改变状态的独立 `pause` / `cancel` 各自拥有其同步迁移产生的新边界。

### 2.2 R2（P2）：跨 `await` 稳定键重定位与运行态复核（[registry.py](../../src/autoagent/host/registry.py)、[host.py](../../src/autoagent/host/host.py)）

- **根因**：`_WorkflowRegistry.iter_infos` 与 `Host._iter_resident_infos` 使用生成器跨 `await storage.list_*` 挂起并持有固定整数下标 `idx` 与初始 `len(...)`。当挂起期间发生并发 `register` / `create_invocation` 或 `close()` 时，有序键列表发生前插位移或被清空，导致元素重复、尾部元素漏读降级为非本地/非驻留，甚至触发 `IndexError`。
- **修复**：
  - 删除跨 `await` 持有下标的生成器 `iter_infos` 与 `_iter_resident_infos`，改为无状态的二分键定位方法 `_WorkflowRegistry.next_info(workflow_id=..., after_key=last_key)`、`_WorkflowRegistry.get_info(key)` 与 `Host._next_resident_info(workflow_id=..., before_key=last_key)`。
  - 在 `list_workflows`、`list_invocations`、`get_workflow_metadata`、`get_invocation` 的每次 `Storage` 异步读取返回后立即调用 `self._require_running(...)`，确保关闭期间恢复时严格抛出 `HostStateError`。
  - 每次 `await peek_storage()` 返回后再按当前 `last_key` 同步定位本地/驻留头项进行比较，消除跨 `await` 的陈旧头项与下标偏移，同时完整保留 100 项全重叠首屏 1 次、20 页共 20 次的线性读页复杂度。

### 2.3 R3（P1）：受控保存错误摘要，杜绝回显异常原文（[host.py](../../src/autoagent/host/host.py)）

- **根因**：`_safe_error_message` 对捕获到的异常调用 `str(exc)` 后截断，若存储驱动或编码器在异常消息中附带了用户输入、业务对象或 SQL 绑定参数，敏感内容会直接写入日志和 `InvocationDetail.last_save_error.message`。
- **修复**：
  - 删除 `_safe_error_message(exc)`，新增受控阶段类型 `SaveStage = Literal["encode", "storage"]` 与 `_format_save_error_summary(operation, stage, error_type)`，仅根据受控的操作名（`boundary` / `respond`）、失败阶段（`encode` / `storage`）和异常类型名（`type(exc).__qualname__`）构造固定格式摘要，全程不调用 `str(exc)` / `repr(exc)`、不记录 `exc_info`。
  - 同步更新既有测试中直接断言自定义异常原文的 2 处断言，并新增 `Codec` 与 `Storage` 携带敏感标记的专项回归测试。

### 2.4 R4（P2）：隔离保存任务创建失败并清理未调度协程（[host.py](../../src/autoagent/host/host.py)）

- **根因**：`_enqueue_ordered_save` 直接调用 `loop.create_task(_run_ordered_save(), ...)` 而未捕获任务工厂异常，失败时既未关闭 `_run_ordered_save` 协程对象，也让异常穿透覆盖了已完成的业务结果或原始 Core 异常。
- **修复**：
  - 先构造 `coro = _run_ordered_save()`，在 `loop.create_task(coro, ...)` 抛出 `Exception` 时立即调用 `coro.close()` 释放未调度协程，按保存失败规则调用 `_record_save_error` 记录错误并返回 `None`，保留既有 `entry.save_tail` 供后续恢复后的保存任务继续串行衔接。
  - 引入单调递增的每实例保存序号 `save_seq` 与 `error_seq`：仅当 `operation == "boundary" and entry.error_seq < seq` 时才清除 `last_save_error`，防止先前仍在飞行的旧边界异步保存稍后成功时误清除本次同步发生的任务创建错误。

## 3. 新增回归测试

- [test_host_workflows_phase4_1_1.py](../../../tests/test_host_workflows_phase4_1_1.py)：
  - `test_r2_concurrent_register_and_close_during_list_workflows`：覆盖 `list_workflows` 首次读取阻塞期间并发注册前插项、第 2 页阻塞期间并发前插注册、以及阻塞期间关闭 `Host` 抛 `HostStateError`。
- [test_host_invocations_phase4_1_2.py](../../../tests/test_host_invocations_phase4_1_2.py)：
  - `test_r1_stale_boundary_waiter_never_overwrites_newer_boundary`：覆盖审查给出的精确复现场景（后台 `submit` 与前台 `run` 双模式、`paused -> cancelled` 恰好 2 次更新、关闭不补写）及 `paused -> 新驱动 completed` 变体。
  - `test_r2_concurrent_create_and_close_during_list_and_get_invocations`：覆盖 `list_invocations` 阻塞期间并发创建运行新任务、翻页期间并发新增、以及 `list_invocations` / `get_invocation` 阻塞期间关闭 `Host` 抛 `HostStateError`。
  - `test_r3_save_errors_never_leak_payloads_into_logs_or_details`：验证 `Storage` 与 `Codec` 异常携带 `SECRET_*` 载荷标记时，日志正文、全部 `LogRecord` 结构化属性及 `last_save_error` 均零泄露，且保留局部成功不清除、完整边界成功清除的语义。
  - `test_r4_save_task_factory_failure_preserves_results_and_exceptions_without_warnings`：通过自定义 Task Factory 仅拒绝 `_run_ordered_save`，覆盖前台 `run` 正常返回、`respond` 正常生效、前台取消保留 `CancelledError`、后台 `submit + wait` 正常返回与 `InvocationControlError` 原样传播、飞行中前序保存完成后不误清后续创建失败错误，并在 `finally` 恢复 Task Factory 后结合 `gc.collect()` 严格断言零未等待协程警告。

## 4. 验证命令与实际结果

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（103 passed） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（103 passed） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed） |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **通过**（926 passed） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1203 passed, 43 skipped） |
| 并发与分页重复稳定性（x5） | `for i in 1 2 3 4 5; do uv run --locked pytest -W error packages/autoagent-host/tests/test_host_invocations_phase4_1_2.py packages/autoagent-host/tests/test_host_workflows_phase4_1_1.py; done` | **通过**（连续 5 轮 24 passed） |
| Ruff Lint & Format | `uv run ruff check . && uv run ruff format --check .` | **通过**（All checks passed / 188 files already formatted） |
| Host 构建打包 & 空白检查 | `uv build --package autoagent-host && git diff --check` | **通过**（构建成功，无空白异常） |

## 5. 未验证项与阶段边界

- **真实 SQL 数据库后端（`DatabaseStorage`）尚未联调**：属于后续 Phase 4.2 范围，本阶段在 `MemoryStorage` 及可控异步 `Storage` 测试桩上完成并发、阻塞与异常验证。
- **`Checkpoint` 生命周期（`checkpoint / unload / load`）与双通道实时事件管线尚未接入**：分别属于后续 Phase 4.1.3 与 Phase 5 范围。
- **外部真实 LLM Live 测试未运行**：Workspace 全量测试中 `autoagent-agent` 的 43 个 live 测试因未配置外部 API Key 按预期跳过。
