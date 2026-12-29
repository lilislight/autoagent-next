# AutoAgent Host — Phase 2 HD-013 重构实施与验证报告

## 1. 背景与依据

- **开发分支**：`host`
- **设计提交**：`7230518`（[HD-013](../DECISIONS.md#hd-013--host-后台提交与等待2026-12-29)、[DESIGN §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[PHASE2.md](../requirements/PHASE2.md)）
- **实现基线**：`60adf8e`
- **范围与约束遵守**：
  - 仅修改 `packages/autoagent-host/src/autoagent/host/host.py`、`packages/autoagent-host/tests/test_host.py`，并新增本报告；
  - 未修改 `autoagent-core`、未新增抽象层或后续阶段设施、未修改已确认的 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`PHASE2.md`、`PHASE2-REVIEW.md` 或历史报告；
  - 未自行验收，未合并 `main`。

## 2. 核心重构摘要

1. **移除 `launch`，改为 `submit`（无兼容别名）**：删除 `Host.launch` 与 `responses` 参数，新增 `async def submit(self, invocation_id: str) -> None`，仅负责校验 Host 生命周期 / Loop / ID 并在无未完成后台 `Task` 时调度 `entry.invocation.run()`。
2. **后台 Task 去重与结算边界**：`submit()` 仅检查 `entry.drive_task`（先结算已完成但回调未运行的旧任务），若已有未完成后台 `Task`（含排队中、运行中、暂停/取消收尾中）直接复用并返回 `None`，不查询 Core `status`、不做受理推断；若无任务或旧任务已结束则使用标准 `loop.create_task(coro, ...)` 调度新任务，创建失败时关闭未消费协程并原样向 `submit()` 传播错误，成功登记后清除旧后台错误与 traceback。兼容 `eager_task_factory` 下任务立即完成的情形：后台 `run()` 抛出的异常（含 `InvocationControlError`）均在 `wait()` 处传播。
3. **`wait()` 取消隔离与异常/取消传播**：`wait()` 捕获调用时刻的未完成 `drive_task` 并通过 `asyncio.shield(task)` 等待；取消等待者仅向该等待者传播 `CancelledError` 而不影响后台 `Task` 或其他等待者；后台 `Task` 自身被取消时与等待者取消明确区分，并记录/传播后台 `CancelledError`；无未完成后台 `Task` 时重抛最近一次后台错误（附带原始 `last_drive_traceback`，避免重复 `wait()` 累积栈帧），否则直接读取 `entry.invocation.result`。
4. **前台控制原语直接委托 Core**：`run`、`resume`、`respond`、`pause`、`cancel` 不经过 `submit`/`wait`、不创建托管驱动或控制 `Task`、不拦截后台槽位、不二次遍历 `responses`，直接委托 `entry.invocation.<op>(...)` 并维护 `updated_at`，完全遵循 Core Control Matrix 与原生取消语义。
5. **优雅关闭适配排队提交与纯前台驱动**：`Host._perform_close()` 在首个 `await` 之前同步检查所有驻留条目的未启动后台 `Task`（`inspect.getcoroutinestate(coro) == CORO_CREATED`）并直接取消，确保排队中的后台提交不会在关闭流程让出控制权（如 `watch.aclose()`）后启动；对已处于 `running` / `pausing` 的后台或纯前台驱动沿用 Core `invocation.cancel()` 等待收尾；对已处于 `cancelling` 且无后台 `Task` 的纯前台驱动通过 Core 公开 `invocation.watch()`（`_wait_until_terminal`）等待其到达终态，不取消调用方业务 `Task`；对无驱动的 `created` / `paused` / `suspended` 保持原状态。
6. **修复 `_HostWatch.aclose()` 吞掉外部取消的问题**：将内部 `next_task` 取消与 `core_iter.aclose()` 收敛进独立清理任务 `_close_core`，外层 `aclose()` 通过 `asyncio.shield(close_task)` 等待清理完成后再重抛捕获的外部 `CancelledError`，避免内部 `next_task` 取消处理吞掉调用方取消信号。

## 3. 删除的冗余逻辑与保留理由（对照 PHASE2.md §9）

### 3.1 删除清单

| 类别 | 删除项（基线 `60adf8e`） | 清理说明 |
| --- | --- | --- |
| 公开入口与分支 | `Host.launch`、`responses` 后台参数分支 | 按 HD-013 彻底移除，无兼容别名 |
| 受理检测与状态推断 | `_is_admitted`、`_wait_admitted`、内部 `invocation.watch()` 受理探测、`prev_status` 状态对比、`responses` 二次遍历 | Host 不再推断 Core 是否受理或预判执行状态，也未用 `sleep`/事件监听/手动推进协程替代 |
| 运行中控制任务管理 | `_start_running_resume`、`_on_control_done`、`_InvocationEntry.control_tasks` 及关闭路径中对 `control_tasks` 的收集/释放 | `resume()` 与 `respond()` 直接委托 Core，不再创建额外控制 `Task` |
| 前台驱动包装与双路径结算 | `_start_drive`、`_await_drive`、`_record_drive_error`、同步受理前/后异常分类、`pause()`/`cancel()` 中多余的 `_settle_done_drive`、`wait()` `except`+`finally` 重复清槽 | 前台 `run()`/`resume()` 直接 `await Core`；后台收敛为 `submit()` + `wait()` + `_settle_done_drive()` + `_on_drive_done()` 最小路径 |
| 无用导入 | `Coroutine`（`collections.abc`）、`field`（`dataclasses`）、`suppress`（`contextlib`） | 随旧路径删除一并清理 |

### 3.2 明确保留的机制与理由

| 保留项 | 理由 |
| --- | --- |
| `_InvocationEntry.drive_task` 与 `_on_drive_done` 中的 `if entry.drive_task is not task: return` | 保护后台任务引用与任务身份，防止已结束但回调延迟执行的旧任务覆盖新提交的 `drive_task`、错误或 `updated_at` |
| `_settle_done_drive`（在 `submit`、`wait`、`get_invocation`、`list_invocations`、`_perform_close` 调用） | 先行处理已完成但 done callback 尚未调度的后台 `Task`，确保异常及时检索且立即重提不产生竞态 |
| `last_drive_error` + `last_drive_traceback` | 保留后台异常身份与原始故障栈，使并发/重复 `wait()` 的 traceback 深度恒定有界；成功登记下一次 `submit()` 或 `close()` 时清空 |
| `_HostWatch`（`WeakSet`、`_closed`、`_close_done`、`_close_core`） | 保留 R2 弱引用 GC 回收与 R3 显式关闭不取消消费者回归，同时通过 `_close_core` + `asyncio.shield` 修复外部取消 `aclose()` 调用方被吞的问题 |
| `created_at` / `updated_at` 与 `Host._perform_close()` 关闭协调 | 维持微秒级时间戳约定，并在不依赖 `has_active_drive` 的前提下完整覆盖排队提交、后台驱动与纯前台驱动的优雅关闭 |
| `_wait_until_terminal`（仅用于 `_perform_close` 中 `status == "cancelling"` 且无 `drive_task` 的纯前台驱动） | Core 对 `cancelling` 状态调用 `cancel()` 会抛 `InvocationControlError`；不修改 Core 的前提下，通过 Core 公开 `watch()` 等待其收尾是满足“纯前台已在取消时只等待收尾且不取消调用方 Task”的最小实现 |

## 4. 重构前后生产代码行数对比

| 文件（`packages/autoagent-host/src/autoagent/host/`） | 重构前（`60adf8e`） | 重构后 | 变化 | 说明 |
| --- | ---: | ---: | ---: | --- |
| `__init__.py` | 45 | 45 | 0 | 无导出变更 |
| `errors.py` | 64 | 64 | 0 | 无变更 |
| `metadata.py` | 461 | 461 | 0 | Phase 1 代码未改动 |
| `registry.py` | 168 | 168 | 0 | Phase 1 代码未改动 |
| `host.py` | 697 | 650 | -47 | 彻底移除 `launch`、受理检测、`control_tasks`、前台包装与重复结算；补齐排队提交关闭、纯前台 `cancelling` 关闭等待、Task 自身取消区分与 `Watch.aclose()` 外部取消传播 |
| **合计** | **1435** | **1388** | **-47** | — |

## 5. 测试迁移、被替代断言与新增覆盖（对照 PHASE2.md §10）

[test_host.py](../../tests/test_host.py) 全部 22 项测试（Host 包总计 44 项）已迁移至 HD-013 语义：

- **被替代的废弃断言**：
  - 移除原 `test_concurrent_drives_admission_and_boundaries` 中“并发两次 `launch` 仅一次受理、另一次立即报错”、“`launch` 返回即证明 Core 已受理”、“`launch(id, responses=...)` 后台审批”及“终态 `launch` 立即抛错”的旧断言；
  - 移除原 `test_caller_cancellation_does_not_cancel_admitted_drive` 中“取消前台 `run()` 隔离不取消驱动”的旧断言（HD-013 改为遵循 Core 原生取消）；
  - 移除原 `test_r1_resume_none_matches_core_and_never_triggers_run` 中 `launch(id, responses=None)` 断言及原 `test_r5_running_approval_pausing_close_race_and_no_orphans` 中依赖后台 `launch(responses=...)` 受理确认的旧断言，保留仍有效的 `resume(None)`、`pausing` 拒绝与零残留任务覆盖。
- **保留与新增的核心覆盖**：
  1. `test_close_stops_queued_submit_and_cancels_pure_foreground_drives`：覆盖排队中 `submit` 在 `close()`（含阻塞 Watch 场景）下绝不启动、纯前台 `run()`（`running` 与 `cancelling`）关闭时按 Core 收尾且不取消调用方 `Task`、零残留 `autoagent-host:*` 任务与 `_close_task` 释放；
  2. `test_submit_api_dedup_concurrency_and_boundaries`：覆盖无 `Host.launch`、`submit` 返回 `None` 且拒收 `responses`、排队中（`has_active_drive=True` 且 `status="created"`）/运行中/暂停中重复 `submit` 复用同一 `Task` 且 Operator 仅执行一次、不同 ID 真并发、暂停后重提、终态重提在 `wait` 处收到 `InvocationControlError`、正常成功与 `failed` 结果；
  3. `test_submit_done_before_callback_and_eager_task_factory`：覆盖旧任务 `done()` 但回调尚未运行即重提（含旧回调延迟回放不覆盖新任务与时间戳）、`loop.create_task` 失败直接从 `submit` 传播且不污染已记录错误、`asyncio.eager_task_factory` 下立即成功/失败/终态重提（`submit` 返回 `None`、`wait` 100 次有界 traceback）；
  4. `test_foreground_run_wait_cancellation_and_submit_control_ordering`：覆盖纯前台 `run` 下 `wait` 立即读取 Live View、前台 `run` 取消遵循 Core、`submit` 后立即 `cancel` / `pause` / 前台 `run` 的真实到达顺序；
  5. `test_parallel_approval_single_pass_mapping_and_atomic_vs_two_step`：覆盖并行分支运行中 `resume` / `respond`、`pausing` 拒绝、重复/`None`/`{}`/未知 ID 拒绝、`_CountingMapping` 验证 `resume`/`respond` 不被 Host 二次遍历、原子 `resume` 与两步 `respond`+`submit`（含中间插入 `pause`）的区别、挂起态前台 `resume` 取消遵循 Core 与零参数 `resume(None)` 回归；
  6. `test_wait_cancellation_isolation_and_task_vs_waiter_cancellation`：覆盖单个 `wait` 取消不影响后台与其他等待者，以及后台 `Task` 自身取消与等待者取消的区分（活跃等待者与后续 `wait` 均收到 `CancelledError`、`get_result` 正常读取、重新 `submit` 清除错误）；
  7. `test_old_waiter_and_new_submit_interleaving`：覆盖旧等待者绑定 `task1` 后与新 `submit`（`task2`）交错时仍收到 `task1` 边界结果，以及失败后重新 `submit` 重置错误；
  8. `test_drive_exception_bounded_traceback_reset_and_no_unretrieved_warnings`：保留并发等待 + 100 次顺序 `wait` 恒定有界 traceback、同步故障 100 次有界、前台错误不覆盖后台异常、无未检索异常警告及关闭释放弱引用验证；
  9. `test_discarded_watches_are_garbage_collected_while_live_ones_survive` & `test_watch_aclose_consumer_isolation_and_external_caller_cancellation`：保留 Watch GC 回收（R2）与消费者显式 `aclose` 不取消消费者（R3）回归，并新增真实 Core watch 同 tick 取消 `aclose()` 调用方与可控慢清理下取消 `aclose()` 调用方两项回归测试，验证完成清理后原样传播外部 `CancelledError`。

## 6. 工程验证结果

环境：Linux，Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0，uv 0.13.12。

| 检查项 | 命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **44 passed in 0.44s** |
| Host 隔离包严格警告测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **44 passed in 0.55s** |
| Workspace 全量测试 | `uv run pytest` | **931 passed in 5.35s**（`autoagent-core` 887 项 + `autoagent-host` 44 项） |
| Ruff Lint（全仓） | `uv run ruff check .` | **通过**（`All checks passed!`） |
| Ruff Format（Host 包） | `uv run ruff format --check packages/autoagent-host` | **通过**（`25 files already formatted`） |
| Ruff Format（全仓） | `uv run ruff format --check .` | 退出码 1：仅基线既有的 `packages/autoagent-core/docs/` 下 10 个 Markdown 文件代码块格式差异，按约束未修改 Core 文件；其余 179 个文件均已通过 |
| Host Build | `uv build --package autoagent-host` | **通过**（生成 `dist/autoagent_host-0.1.0.tar.gz` 与 `dist/autoagent_host-0.1.0-py3-none-any.whl`） |
| Diff 空白/冲突检查 | `git diff --check` | **通过**（无输出，退出码 0） |

## 7. 未执行项与剩余风险

- **已确认事实**：HD-013 与 `PHASE2.md` §5、§6、§9、§10 所要求的代码清理、提交/等待/控制语义、Watch 外部取消传播以及全部工程门禁（Host 隔离测试、全仓测试、Lint、Host Format、Build、Diff）均已通过验证。
- **未执行项**：未在 Windows / macOS 上运行跨平台验证；未运行性能基准（Phase 2 无性能门禁）。
- **剩余风险与边界说明**：
  1. 按 HD-013 明确取舍，`submit()` 仅保证任务已登记或复用而不等待 Core 开始执行，紧随 `submit()` 的控制请求（`cancel`/`pause`/前台 `run`）可能先于排队中的后台任务到达 Core，需由调用方按实际顺序处理；
  2. `Host._perform_close()` 对处于 `cancelling` 状态的纯前台驱动依赖 Core 公开 `invocation.watch()` 观察终态。若未来 Core 引入非终态退出 `cancelling` 的语义，需同步复核该等待路径；
  3. 仅依赖 `asyncio.eager_task_factory` 以外的自定义非标准 Task 工厂（若传入的 `get_coro()` 非标准协程对象）时，`inspect.getcoroutinestate` 假设底层为 `entry.invocation.run()` 生成的标准协程对象（当前由 `Host.submit()` 自身创建并保证成立）。
