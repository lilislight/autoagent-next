# AutoAgent Host — Phase 2 审查问题修复与冗余清理报告

## 1. 背景与依据

- **开发分支**：`host`
- **审查基线**：`97f03c2`
- **修复要求提交**：`440737b`（[PHASE2-REVIEW.md](../reviews/PHASE2-REVIEW.md)）
- **约束遵守**：本次修复严格保持 Phase 2 公开 API 与已确认契约（[DESIGN.md §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[HD-011 / HD-012](../DECISIONS.md)、[PHASE2.md](../requirements/PHASE2.md)）；未修改 `autoagent-core`、未依赖 Core 私有实现、未修改设计/决策/路线图/需求/审查文档及原 [REPORT-PHASE2.md](REPORT-PHASE2.md)。

## 2. 基线复现与 R1–R5 逐项修复情况

修复前在基线 `440737b` 上独立运行探针脚本，确认 R1–R4 全部稳定复现：

- **R1 基线复现**：原生 `Invocation(wf).resume(None)` 抛出 `InvocationControlError`；基线 `host.resume(id, None)` 直接执行零参数 Workflow 至 `completed`（`outputs = {'e': 42}`）。
- **R2 基线复现**：同一未启动 Invocation 上循环 100 次 `async for _ in host.watch(id): break` 并丢弃引用后执行 `gc.collect()`，`len(host._watches) == 100`，且 `_HostWatch` 不支持弱引用。
- **R3 基线复现**：消费者在首帧后阻塞在下一次取值，另一协程执行 `await watcher.aclose()`，消费者 Task 以 `CancelledError` 退出，循环后业务代码未执行（`after_loop = False`）。
- **R4 基线复现**：受理后故障注入驱动失败后连续调用 10 次 `wait(id)`，异常 traceback 深度由 8 逐次线性增长至 26（每次 +2 帧）。
- **R5 静态审查风险**：基线 `_submit_running_resume` 手动 `coro.send(None)`、取消首次 yield 的未知 Future 并 `coro.close()`，耦合 Core `resume()` 协程内部结构。

### 逐项修复与根因说明

| 编号 | 状态 | 根因 | 修复方式 |
| --- | --- | --- | --- |
| **R1** | 已修复 | `_start_drive` 通过 `responses is None` 选择 `run()` 还是 `resume(responses)`，而 `Host.resume(id, responses)` 直接把 `responses` 透传给 `_start_drive`，导致动态传入 `None` 被误判为 `run()`。 | 改为由公开入口显式选择 Core 协程并传入 `_start_drive(loop, entry, coro)`：仅 `launch(id, *, responses=None)` 以 `responses is None` 选择 `invocation.run()`；`resume(id, responses)` 始终委托 `entry.invocation.resume(responses)`，由 Core 原样校验并抛 `InvocationControlError`。 |
| **R2** | 已修复 | `Host._watches` 使用强引用 `set[_HostWatch]`，且 `_HostWatch.__slots__` 未包含 `"__weakref__"`，导致未迭代或提前 `break` 丢弃的订阅无法回收。 | 为 `_HostWatch.__slots__` 增加 `"__weakref__"`，将 `Host._watches` 改为 `weakref.WeakSet[_HostWatch]`。无外部引用且无在途取值的订阅可被 GC 正常回收；仍由调用方持有或正阻塞在 `__anext__` 中的订阅（由消费者协程帧持有强引用）继续保留在 `WeakSet` 中，可继续迭代并在 `Host.close()` 时唤醒结束。 |
| **R3** | 已修复 | `_HostWatch` 同时维护 `_done` 与 `_closed_by_host` 两个标志；显式 `aclose()` 仅置 `_done = True` 而不置 `_closed_by_host`，导致 `__anext__` 捕获 `CancelledError` 时误判为外部取消并向消费者重抛 `CancelledError`。 | 合并为单一 `_closed` 标志，显式 `aclose()` 与 `Host.close()` 共用同一关闭路径；在 `__anext__` 的 `except asyncio.CancelledError` 中结合 `self._closed` 与 `asyncio.current_task().cancelling() == 0` 精准区分内部关闭与外部消费者取消：内部关闭转为 `StopAsyncIteration` 正常结束循环，外部取消（含与关闭并发时的外部取消）原样重抛 `CancelledError`；新增 `_close_done` Future 协调并发 `aclose()` 与 `Host.close()` 竞争。 |
| **R4** | 已修复 | Python 重复 `raise exc` 会原地向 `exc.__traceback__` 前置新调用帧；并发等待者通过 `asyncio.shield(task)` 收到同一可变异常对象时亦会彼此串联调用栈。 | 在 `_InvocationEntry` 中与 `last_drive_error` 一并保存首次捕获的原始 `last_drive_traceback`（由 FIFO 优先执行的 `_on_drive_done` 或同步失败路径统一经 `_record_drive_error` 采集）；`wait()` 及 `_await_drive()` 重抛时统一使用 `exc.with_traceback(entry.last_drive_traceback)`，既保持原异常对象身份（`is`）、类型与原始故障帧，又使重复 `wait()` 与多并发等待者的 traceback 深度恒定有界；下次驱动受理或 `Host.close()` 时一并清空 `last_drive_error` 与 `last_drive_traceback`。 |
| **R5** | 已修复 | 基线 `_submit_running_resume` 手动 `coro.send(None)`、取消首次 yield 的 Future 并提前 `coro.close()`，依赖 Core `resume()` 首次挂起位置与 shield 实现细节。 | 完全移除 `_submit_running_resume` 中的手动协程推进、取消未知 Future 与 `coro.close()`。运行中审批统一通过标准 `asyncio.Task(entry.invocation.resume(responses), loop=loop, eager_start=True)` 完整执行 Core 公开 `resume()`，将控制任务登记在独立的 `entry.control_tasks`（与唯一 `entry.drive_task` 严格分离，不替换驱动槽、不在结束时清除驱动槽、通过 `_on_control_done` 回收异常并在 `Host.close()` 一并等待收尾）。前台 `resume()` 直接经 `_await_drive` 等待该控制任务；后台 `launch(id, responses=...)` 经 `_wait_admitted` 通过 Core 公开状态（`state.status` / `state.suspensions` 及公开 `invocation.watch()` 兜底竞态）验证响应已被 Core 消费后立即返回，不依赖固定次数 `sleep(0)` 或首次挂起位置。 |

## 3. 冗余代码清理内容与保留理由

### 实际清理项

1. **Watch 路径清理（`_HostWatch`）**：
   - 删除 `_finish_step` 与 `if next_task.done():` 分支：利用 Python `await next_task` 对已完成 Task 零让步直接取结果/抛异常的特性，合并立即完成与阻塞完成两条结果/异常路径。
   - 删除 `_closed_by_host`、`_done` 双标志与 `_close_from_host` 包装方法：收敛为单一 `_closed` 标志与统一 `aclose()`。
   - 删除重复 `aclose()` 嵌套判断、冗余 `if entry is None:` 死分支及 `getattr(core_iter, "aclose", None)` 推测性防护。
   - 移除 `suppress(BaseException)`，收窄为显式 `suppress(asyncio.CancelledError, StopAsyncIteration, InvocationControlError)`。
2. **驱动与入口路径清理（`Host`）**：
   - 消除 `_start_drive` 的 `tuple[Task | None, Result | None]` 双可空返回、`assert task is not None` 及 `raise_admitted_error` 布尔开关；统一返回 `asyncio.Task[InvocationResult]`，复用 `_await_drive` 与 `_record_drive_error` 统一同步/异步异常管理。
   - 抽取内部 `_resolve_entry(operation, invocation_id, *, settle=False)`，消除 10 个公开方法中重复的 `_require_running` + `_require_entry` + `_settle_done_drive` 样板代码。
   - 简化 `_require_running`：将 `_HostLifecycle.CREATED` 的值设为 `"not started"`，以单条状态判断替代三分支 `if`。
3. **生命周期清理（`Host.close`）**：
   - 修复立即完成的 `eager_start=True` 关闭任务在 `finally` 清空 `_close_task` 后又被 `self._close_task = close_task` 赋回的引用残留缺陷。
   - 抽取 `_release_resources()` 统一未启动直接关闭与正常关闭收尾后的全部引用释放（含 `control_tasks`、`last_drive_error`、`last_drive_traceback`、`_close_task` 等）。

### 明确保留的路径及理由

- **`_started` 独立布尔属性**：需区分“从未启动即关闭”（`started=False, closed=True`）与“启动后关闭”（`started=True, closed=True`），与 `_state` 共同准确表达只读属性契约。
- **`_on_drive_done` 中的 `if entry.drive_task is not task: return`**：保护旧驱动回调在竞争窗口下绝不清除后续新启动的驱动槽位。
- **`_wait_admitted` 中的公开 `watch()` 兜底循环**：尽管当前 Core 的 `run()`/`resume()` 在同步阶段完成受理（快路径 O(1) 直接返回，不创建 `watch`），保留基于 Core 公开状态与 `watch()` 的兜底竞态可确保不将“首次挂起”或“创建 Task”误当受理证据，即使未来 Core 调整内部异步边界仍满足契约。

## 4. 修复前后生产代码行数对比

| 文件（`packages/autoagent-host/src/autoagent/host/`） | 修复前（`97f03c2`） | 修复后 | 变化 | 说明 |
| --- | ---: | ---: | ---: | --- |
| `__init__.py` | 45 | 45 | 0 | 无公开导出变更 |
| `errors.py` | 64 | 64 | 0 | 无变更 |
| `metadata.py` | 461 | 461 | 0 | Phase 1 代码未改动 |
| `registry.py` | 168 | 168 | 0 | 保持批次原子注册与版本解析不变 |
| `host.py` | 661 | 697 | +36 | 清理 Watch/Drive/Close 冗余逻辑（净减 `_finish_step`、双标志、双可空返回、重复入口样板等）的同时，新增 R3 并发关闭协调、R4 原始 traceback 保管、R5 标准控制任务跟踪及基于 Core 公开状态的 `_wait_admitted` 受理确认 |
| **合计** | **1399** | **1435** | **+36** | — |

## 5. 新增回归测试与实际验证结果

在 [test_host.py](../../tests/test_host.py) 中保留全部既有 16 项有效测试（仅修正无新增弱化），新增 5 项针对 R1–R5 的回归测试：

1. `test_r1_resume_none_matches_core_and_never_triggers_run`：对照原生 `Invocation.resume(None)`，覆盖 `created`（零参数计数验证未执行）、`paused`、`suspended`（`None`/`{}`/未知 ID 均不消耗挂起项、合法回复继续可用）、运行中驱动（不干扰原驱动）及 `launch(id, responses=None)` 原有行为。
2. `test_r2_discarded_watches_are_garbage_collected_while_live_ones_survive`：Host 运行期间通过 `weakref` + `gc.collect()` 验证 100 个未取值订阅与 100 个提前 `break` 丢弃订阅全部回收；验证调用方保留引用的提前 `break` 订阅可继续迭代；验证仅由阻塞消费者协程持有的在途订阅不会提前丢失且在 `Host.close()` 时正常唤醒。
3. `test_r3_explicit_watch_aclose_ends_consumer_without_cancelling_it`：同步信号确认阻塞后调用显式 `aclose()` 与重复 `aclose()`，验证消费者不被取消且执行循环后业务代码；覆盖独立订阅、外部消费者取消传播 `CancelledError`、终态恰好交付一次、`aclose()` 与 `Host.close()` 并发竞争及零未检索异常。
4. `test_r4_repeated_wait_keeps_bounded_traceback_and_same_exception`：覆盖异步 post-admission 故障下 5 个并发等待者 + 同调用点 100 次连续 `wait()`，以及同步 post-admission 故障下 100 次连续 `wait()`，断言对象身份一致、traceback 深度恒定有界、保留原始故障帧、准入错误不覆盖已保存异常、正常 `failed` 结果与 `get_result()` 正常、关闭后经 `weakref` 验证异常引用释放。
5. `test_r5_running_approval_pausing_close_race_and_no_orphans`：并行分支中验证 `pausing` 状态下 `resume`/`launch(responses=...)` 均被 Core 立即拒绝；验证后台 `launch(id, responses=...)` 在释放阻塞分支前返回且响应确已消费（`suspension_count == 0` 且延续事件触发）；覆盖重复提交拒绝、运行中审批控制任务与 `Host.close()` 竞争后零残留 `autoagent-host:*` Task、空闲 Host 关闭后 `_close_task is None` 及零未检索异常。

### 实际验证记录（Linux，Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0）

| 检查项 | 命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **43 passed in 0.53s**（原 38 项 + 新增 5 项回归） |
| Host 隔离包严格警告测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **43 passed in 0.49s** |
| Workspace 全量测试 | `uv run pytest` | **930 passed in 5.26s**（`autoagent-core` 887 项 + `autoagent-host` 43 项） |
| Ruff Lint（全仓） | `uv run ruff check .` | **通过**（`All checks passed!`） |
| Ruff Format（Host 包） | `uv run ruff format --check packages/autoagent-host` | **通过**（`23 files already formatted`） |
| Host Build | `uv build --package autoagent-host` | **通过**（生成 `dist/autoagent_host-0.1.0.tar.gz` 与 `dist/autoagent_host-0.1.0-py3-none-any.whl`） |
| Diff 空白/冲突检查 | `git diff --check` | **通过**（无输出，退出码 0） |

## 6. 未解决问题、未执行测试及剩余风险

- **未解决问题**：R1–R5 全部在 Host 层使用 Core 公开 API 完整解决，未发现需要修改 `autoagent-core` 的阻塞缺口。
- **全仓 Format 说明**：`uv run ruff format --check .` 仍会报告 `packages/autoagent-core/docs/` 下 10 个基线既有 Markdown 文件的代码块格式差异；按要求未触碰 `autoagent-core` 文件，已确认 `packages/autoagent-host` 全部文件格式通过。
- **未执行项**：未在 Windows/macOS 上运行跨平台测试；未执行性能基准（Phase 2 无性能验收门禁）。
- **剩余风险**：`_wait_admitted` 的兜底分支依赖 Core 公开状态在受理时变更（`status` 或 `suspensions` 变化）；若未来某 Core 版本存在“受理后既不改变 `status` 也不改变 `suspensions` 且未完成”的异步操作，需由 Core 提供显式受理回执。当前 Core 所有合法 `run`/`resume` 均在同步步即完成状态/挂起变更，快路径已完全覆盖。
