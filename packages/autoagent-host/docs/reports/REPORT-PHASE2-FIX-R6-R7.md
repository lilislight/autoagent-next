# AutoAgent Host — Phase 2 审查问题 R6 / R7 修复报告

## 1. 背景与依据

- **开发分支**：`host`
- **审查基线**：`1dc1cb2`
- **设计依据**：根 `AGENTS.md`、[DESIGN.md §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约)、[DECISIONS.md HD-013](../DECISIONS.md#hd-013--host-后台提交与等待2026-12-29)、[PHASE2.md](../requirements/PHASE2.md)
- **约束遵守**：本次仅修改 `packages/autoagent-host/src/autoagent/host/host.py`、`packages/autoagent-host/tests/test_host.py`，并新增本报告；未修改 `autoagent-core`、公开 API、已确认设计/决策/路线图/需求文档或既有审查与实施报告，未引入新的抽象层，保留 `inspect.getcoroutinestate` 排队判断，未自行验收，未合并 `main`。

## 2. 基线复现结果（`1dc1cb2`）

修复前在基线 `1dc1cb2` 上执行独立探针，稳定复现 R6 与 R7：

- **R6 基线复现**：前台 `host.run(id)` 进入阻塞 Operator -> `host.cancel(id)` 触发取消并阻塞于 Operator `finally` 清理阶段 -> `await host.submit(id)` 排队新后台 `Task` -> `await host.close()` 立即返回：
  - 实测输出：`host.closed=True, clean_done=False, run_task.done=False, cancel_task.done=False`（`close()` 提前完成，遗漏正在取消的前台驱动）。
- **R7 基线复现**：
  - **R7a（运行期间）**：前台 `host.run(id)` 已进入阻塞 Operator（`status == "running"`），等待 5ms 后查询摘要，实测 `created_at=1798538244555233, updated_at_while_running=1798538244555233, changed=False`（停留在创建时刻）；
  - **R7b（非取消异常退出）**：在 Core `_settle_slot` 注入 `RuntimeError` 使前台 `run()` 异常退出后查询摘要，实测 `created_at=1798538244555233, updated_at_after_err=1798538244555233, changed=False`（遗漏更新）。

## 3. 根因分析与修复方案

### R6（P1）：`Host.close()` 遗漏正在取消的前台驱动

- **根因**：`Host._perform_close()` 原条件为 `if status == "cancelling" and drive_task is None:`，隐含假设“只要 `entry.drive_task` 非空，等待 `drive_task` 就能覆盖当前 Core 驱动的收尾”。在 HD-013 语义下，`submit()` 允许对正在执行或正在取消的前台 Invocation 排队创建后台 `Task`，此时 `entry.drive_task` 并非正在运行的前台 Core 驱动；关闭阶段第一步取消了该排队 `drive_task` 后，第二步因 `drive_task is not None` 跳过了 `_wait_until_terminal(entry.invocation)`，导致 `close()` 未等待前台驱动的 Operator 清理完成即提前结束。
- **修复方式**：将 [host.py](../../src/autoagent/host/host.py) 中 `_perform_close()` 的判断收敛为 `if status == "cancelling":`，直接复用 `_wait_until_terminal(entry.invocation)` 等待所有处于 `cancelling` 状态的 Invocation 到达终态，不再依据 `drive_task is None` 跳过等待。
- **行为验证**：
  - 不重复调用 Core `cancel()`，不取消外部调用方业务 `Task`；
  - 保留排队中后台 `Task` 的同步取消保护；
  - 若后台 `drive_task` 自身正处于 `cancelling`，`_wait_until_terminal`（基于 Core 只读 `invocation.watch()`）与 `drive_task` 在同一终态边界同时结束，无额外副作用；
  - 无活跃驱动的 `created`、`paused`、`suspended` 保持原状态不变，`close()` 保持并发共享等待与幂等语义。

### R7（P2）：前台执行与控制路径 `updated_at` 更新不完整

- **根因**：`Host.run()` 与 `Host.resume()` 原实现仅在正常返回及 `except asyncio.CancelledError` 时更新 `entry.updated_at`，未在进入执行前刷新时间戳，也遗漏了其他异常退出路径；`Host.pause()` 与 `Host.cancel()` 仅在正常返回后更新，过渡态（`pausing` / `cancelling`）与异常/取消退出路径未覆盖。
- **修复方式**：统一将 `Host.run()`、`Host.resume()`、`Host.pause()`、`Host.cancel()` 收敛为对称的入口 + `try / finally` 模式（[host.py](../../src/autoagent/host/host.py)）：在委托 Core 前更新 `entry.updated_at = _now_us()`，并在 `finally:` 中再次刷新 `entry.updated_at = _now_us()`；同步方法 `Host.respond()` 保持在 Core 接受回复后刷新 `entry.updated_at = _now_us()`；全程不修改 `created_at`，不引入受理检测、内部 Watch、额外 Task 或状态机，不改变任何 Core 异常或 `CancelledError` 传播语义。
- **生产代码行数变化**：`host.py` 保持 `650` 行（`+21 / -21`，净变化 `0` 行），`autoagent-host` 生产代码总计 `1388` 行。

## 4. 新增回归测试

在 [test_host.py](../../tests/test_host.py) 保留全部原有 22 项测试并新增 2 项确定性回归测试（Host 包总计 46 项）：

1. `test_r6_close_waits_for_cancelling_foreground_even_with_queued_submit`：使用 `asyncio.Event` 严格复现前台 `run()` -> `cancel()` 进入清理阻塞 -> `submit()` 排队 -> 并发 `close()` 场景，验证释放清理前 `host.closed is False` 且所有任务未完成，释放后 `close()`、`run_task`、`cancel_task` 均以 `cancelled` 正常收尾且外部调用方 `Task` 未被取消；同时验证同 Host 内排队 `created` 未启动、`paused`/`suspended` 保持原状态、`close()` 幂等、无残留 `autoagent-host:*` 任务与未检索异常。
2. `test_r7_foreground_and_control_updated_at_lifecycle`：通过单调递增确定性时钟覆盖前台 `run()`、`resume()` 在运行期间、正常完成、外部取消与非取消异常退出（Core 故障注入）下的 `updated_at` 递进更新与 `created_at` 不变性，并覆盖 `pause()`（`pausing` -> 结束）、`cancel()`（`cancelling` -> 结束）与 `respond()` 的时间戳维护。

## 5. 工程验证命令与实际结果

环境：Linux，Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0，uv 0.13.12。

| 检查项 | 命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **46 passed in 0.56s** |
| Host 隔离包严格警告测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **46 passed in 0.55s** |
| Workspace 全量测试 | `uv run pytest` | **933 passed in 5.39s**（`autoagent-core` 887 项 + `autoagent-host` 46 项） |
| Ruff Lint（全仓） | `uv run ruff check .` | **通过**（`All checks passed!`） |
| Ruff Format（Host 包） | `uv run ruff format --check packages/autoagent-host` | **通过**（`26 files already formatted`） |
| Host Build | `uv build --package autoagent-host` | **通过**（生成 `dist/autoagent_host-0.1.0.tar.gz` 与 `dist/autoagent_host-0.1.0-py3-none-any.whl`） |
| Diff 空白/冲突检查 | `git diff --check` | **通过**（无输出，退出码 0） |

注：全仓 `uv run ruff format --check .` 仍仅报告基线既有未触碰的 `packages/autoagent-core/docs/` 下 10 个 Markdown 文件代码块格式差异；`packages/autoagent-host` 全部文件格式检查通过。

## 6. 未执行项与剩余风险

- **已确认事实**：R6、R7 均已在基线复现并在修复后经回归测试与全套工程门禁验证通过。
- **未执行项**：未在 Windows / macOS 上运行跨平台测试；未执行性能基准（Phase 2 无性能门禁）。
- **剩余风险与已知边界**：
  1. 为避免引入受理检测或复制 Core 状态机，`run`/`resume`/`pause`/`cancel` 在委托 Core 前即刷新 `updated_at`；若 Core 当即抛出 `InvocationControlError` 拒绝本次调用，`updated_at` 仍会被刷新为当前微秒时间戳（`created_at` 不变，且不会回退并发操作的更新）。
  2. `_perform_close()` 对排队未启动后台任务的判断仍保留 `inspect.getcoroutinestate(drive_task.get_coro()) == inspect.CORO_CREATED`（按本次要求保持不变）。
