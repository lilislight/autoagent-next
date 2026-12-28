# 重入控制与 SubWorkflow 端点作用域修复报告

2026-12-27，分支 `core-dev`。审查基线 `c34ed09d833b644d787a3f78c965b806b7a9c869`，首轮修复提交 `f48bff8d49537b8db40b50255ce9a07d3bcd0eb0`，自挂载前缀碰撞补充修复提交 `5fde2e5ebfb10a86bd7a6295ec45fbdb906a2848`。本次仅针对三项正确性问题做最小化修复与回归验证，未扩展功能、未改动既有公开契约，待 Review 与负责人验收。

## 1. 三个问题的实际复现结果

在审查基线 `c34ed09`（CPython 3.12.16，Linux x86_64）上编写正式回归测试并执行复现：

1. **Pause / Cancel 后仍继续分配新的 Segment（P1）**
   - 场景：`asyncio.eager_task_factory` 下运行 `Map(max_concurrency=3)`（输入 `[1, 2, 3]`），并在同一批次附加兄弟 runnable 节点 `peer`；首个 Unit 执行时通过 `asyncio.create_task(invocation.pause())` 发起暂停。
   - 基线实际结果：`mapped` 观测记录为 `[(1, "running"), (2, "pausing"), (3, "pausing")]`，同批 `peer` 也在 `"pausing"` 状态下启动，最终 `Invocation.run()` 直接返回 `completed` 而非 `paused`。同理在首个 Unit 内发起 `cancel()` 时，`_admit_segments()` 仍继续提交后续 Unit 与同批节点（共创建 5 个 `_run_slot` Task）。
2. **`OperatorCallStarted` 同步回调触发取消后仍执行业务 Handler（P1）**
   - 场景：`asyncio.eager_task_factory` 下注册 `runtime_event_handler`，在收到 `OperatorCallStarted` 时通过 `asyncio.create_task(invocation.cancel())` 发起取消，分别覆盖同步 Entry、异步 Entry、Continuation、Map Unit 与 Stream 五种入口。
   - 基线实际结果：业务 Handler（以及 Stream `Reducer.initial` / `add` / `finish`、`chunk` User Event Mapper）仍在 `Invocation` 已进入 `"cancelling"` 状态后被实际调用（例如同步 Entry 记录 `[("entry", 7, "cancelling")]`），随后才在终态收敛为 `cancelled`，产生本应避免的业务副作用。
3. **`SubWorkflow` 非法边端点跨作用域或自挂载前缀碰撞（P2）**
   - 跨外层/跨兄弟场景：子工作流含 `entry`、`end`（配置合法 `input_mapping`）及 `Edge("fine", "entry", "end")`、`Edge("bad", "missing", "end")`，`missing` 在子工作流内不存在；父工作流含 `Node("missing", ...)`、`SubWorkflow("stage", child)` 与 `Edge("start", "missing", "stage")`。同时构造非法 `target`、多层嵌套与祖先节点同名、兄弟 `SubWorkflow` 显式展开名或前缀拼接碰撞（`"a"` 内引用 `"b/x"` 与兄弟 `SubWorkflow("a/b", ...)` 内的 `"x"`）场景。基线 `c34ed09` 上全部意外编译成功，父节点 `missing` 产生 `stage/bad` 与 `start` 两条出边。
   - 自挂载前缀碰撞边缘场景（在 `f48bff8` 补充核查中确认）：当 `SubWorkflow("a", child)` 内的 `child` 误写带自身父挂载前缀的边（如三节点链 `entry -> mid -> end` 附加 `Edge("bad", "entry", "a/end")` 或 `Edge("bad", "a/entry", "end")`，以及多层 `SubWorkflow("a", ... -> SubWorkflow("b", leaf))` 中误写 `"a/b/end"`）时，由于 `_endpoint()` 回退返回 `"a/end"` 而当前帧 `node_ids` 恰好包含 `"a/end"`，导致反查 `node_ids` 时静默编译成功（若已有同端点直连边则错误码漂移为 `EDGE_DUPLICATE_ENDPOINTS`），而改挂为 `SubWorkflow("b", child)` 时才报 `EDGE_ENDPOINT_UNKNOWN`。

## 2. 根因分析

1. **`_admit_segments()` 缺少运行态复核**：`_drive_segments()` 仅在调用 `_admit_segments()` 前检查 `state.observation.status == "running"`，但 `_admit_segments()` 的外层 `while state.runnable:` 与内层 `while not execution.abandoned and execution.active < limit ...:` 循环均未复核 `state.observation.status`。在 `asyncio.eager_task_factory` 下，`drive.submit()` 创建的 `_run_slot` Task 会在返回前同步执行用户代码或同步回调并将状态推进至 `"pausing"` 或 `"cancelling"`，而外层/内层循环返回后继续弹出 `runnable` 节点与分配后续 `Map` Unit。
2. **`execute_segment()` 在 `call.start()` 后无条件进入 `_invoke()`**：`execute_segment()` 调用 `call.start(...)` 同步投递 `OperatorCallStarted` 事件；若同步回调在 `eager_task_factory` 下触发 `invocation.cancel()`，`state.observation.status` 已变为 `"cancelling"`（或当前 `execution.abandoned` 已置位），但 `execute_segment()` 返回后没有取消短路检查，继续执行 `_invoke()`。
3. **`expansion._endpoint()` 未显式区分帧内合法解析与回退原始字符串**：`_endpoint()` 对既不在当前 `frame.endpoints` 中、`frame.prefix + original` 也不在当前帧 `node_ids`（合法向下展开的子节点显式路径）中的原始字符串原样回退返回。不仅在冒泡合入外层 `frame.edges` 后会被外层或兄弟同名节点“认领”，即便在当前帧内反查 `node_ids` 也会因回退字符串恰好撞上当前帧自身的挂载前缀（如 `frame.prefix == "a/"` 时误写 `"a/end"`）而被误判为合法。

## 3. 修复方案

1. **调度准入重入收敛（[runtime.py](../../src/autoagent/core/runtime/runtime.py)）**
   - 在 `_admit_segments()` 外层循环增加 `state.observation.status == "running"` 条件，防止进入 `"pausing"` 或 `"cancelling"` 后继续从 `state.runnable` 弹出同批其他节点。
   - 在 `_admit_segments()` 内层循环增加 `state.observation.status == "running"` 条件（位于 `_take_unit(execution)` 之前），一旦前序 Unit 将状态推进至非 `"running"`，立即停止分配新 Unit；由于 `_admit_segments()` 末尾在 `execution.next_index < total` 时会将当前 `key` 放回 `state.runnable`，剩余未分配的 Unit（`next_index`、`active`、`remaining`）与未弹出的其他 `runnable` 节点均完整保留，支持直接 `run()` 或经 `checkpoint()` / `unload()` / `from_checkpoint()` 恢复且不重复执行已完成 Unit。
2. **`OperatorCallStarted` 重入取消短路（[runtime.py](../../src/autoagent/core/runtime/runtime.py)、[unit.py](../../src/autoagent/core/executor/unit.py)）**
   - 在 `_run_slot()` 中仅当 `call is not None`（即开启了会发送 `OperatorCall*` 的 `standard` / `full` 事件级别）时构造单次槽位级判定 `aborted = lambda: execution.abandoned or state.observation.status == "cancelling"`，在 `off` / `basic` 级别下保持 `None`（零闭包分配）。
   - `execute_segment()` 新增可选末尾参数 `aborted: Callable[[], bool] | None = None`；在 `call.start(...)` 与 `del continuation` 之后立即检查 `if aborted is not None and aborted(): return None`，跳过 `_invoke()`、Stream 迭代/归约及挂起接纳。
   - 返回 `_run_slot()` 后复用既有 `state.observation.status == "cancelling"` 分支：由 `call.cancelled("invocation_cancelled")` 与 `_cancel_execution(...)` 正常发出 `OperatorCallCancelled`、`NodeCancelled` 与终态 `InvocationCancelled`，不触发 `OperatorCallFailed`、不计入业务错误、不触发 `RetryPolicy`、不执行 `OutputBinding` 与下游路由，并在 `finally` 中正常清理 `_SlotAccess`、`bindings` 借用、`ContextVar` 与计时状态。
   - 严格区分 `pausing` 与 `cancelling`：`OperatorCallStarted` 发出代表当前 Segment 已被准入启动，`pausing` 不触发 `aborted()`，当前已启动的单个 Segment 按既有 DESIGN §8.3 契约正常执行完毕并收敛为 `paused`，后续 Unit 不再启动。
3. **`SubWorkflow` 边端点显式命中判定与裁剪协同（[expansion.py](../../src/autoagent/core/compiler/expansion.py)）**
   - `_endpoint()` 改为显式返回 `(resolved, valid: bool)`：仅当端点命中 `frame.endpoints.get(original)`（当前层直接声明的普通 `Node` 或 `SubWorkflow` 占位符，含局部 ID 本身带 `/` 的合法节点如 `Node("a/end")`），或 `qualified = frame.prefix + original` 命中当前帧 `node_ids`（当前层向下引用子/孙 `SubWorkflow` 展开保留节点的合法显式相对路径，如 `"sub/keep_end"`、`"kept/inner/end"`）时返回 `valid = True`；其余情况统一返回 `(original, False)`，不再通过回退字符串反查 `node_ids`。
   - `_AuthoredEdge` 增加编译期布尔字段 `invalid_source: bool = False` 与 `invalid_target: bool = False`，在 `_add_edges()` 中直接记录 `not valid_source` 与 `not valid_target`，同时消除外层/祖先/兄弟碰撞与自挂载前缀碰撞。
   - 在 `_select()` 中忽略 `invalid_target` 对 `incoming` 的影响，以及 `invalid_source` 对 `outgoing` 的影响（若 `source` 合法而 `target` 非法，仍保留该 `source` 存在出边的事实但目标置空），防止非法端点干扰默认 entry/exit 边界推断。
   - 在 `expand()` 逐层可达性裁剪中，保留满足 `(not item.invalid_source and item.edge.source in reachable) or (item.invalid_source and not item.invalid_target and item.edge.target in reachable)` 的边：既保证不可达死分支（以及被外层整块裁掉的子 `SubWorkflow`）上的非法边按既有裁剪语义一并丢弃、不被无条件报错，又保证任何连接到可达子图的非法 `source` 或非法 `target` 边都会保留并在 `root.edges` 检查中统一抛出 `WorkflowCompileError(..., code="EDGE_ENDPOINT_UNKNOWN")`。

## 4. 修改文件

| 文件 | 变更说明 |
| --- | --- |
| [runtime.py](../../src/autoagent/core/runtime/runtime.py) | `_admit_segments()` 内外层循环补充 `state.observation.status == "running"` 检查；`_run_slot()` 在 `call is not None` 时向 `execute_segment()` 传入槽位级 `aborted` 判定 |
| [unit.py](../../src/autoagent/core/executor/unit.py) | `execute_segment()` 新增可选 `aborted` 回调参数，在 `call.start(...)` 后若已进入取消/弃置状态则直接短路返回 |
| [expansion.py](../../src/autoagent/core/compiler/expansion.py) | `_endpoint()` 显式返回 `(resolved, valid)`，`_AuthoredEdge` 记录帧内 `invalid_source` / `invalid_target`，隔离 `_select()` 边界统计，配合可达裁剪对保留下来的越界未知端点统一抛出 `EDGE_ENDPOINT_UNKNOWN` |
| [test_correctness_runtime.py](../../tests/test_correctness_runtime.py) | 新增重入 `pause()` / `cancel()` 批次准入控制、`checkpoint` 恢复及 `OperatorCallStarted` 回调重入取消/暂停等 12 项回归测试 |
| [test_subworkflow.py](../../tests/test_subworkflow.py) | 新增父层、多层祖先、兄弟 `SubWorkflow`、自挂载前缀碰撞及合法斜杠局部节点 / 显式 expanded ID / 不可达死分支裁剪对照等 13 项回归测试 |

## 5. 新增回归测试

共新增 **25** 个测试用例（含参数化展开项）：

- **问题 1（6 项，位于 [test_correctness_runtime.py](../../tests/test_correctness_runtime.py)）**
  - `test_eager_pause_in_first_map_unit_stops_batch_admission_and_resumes_once`（4 组参数：`map-only`/`with-peer` × `direct`/`checkpoint`）：验证 `eager_task_factory` 下首个 `Map` Unit 触发 `pause()` 后，后续 Unit 与同批 `peer` 节点均不启动，状态收敛为 `paused`；直接 `run()` 与经 `checkpoint()` + `unload()` + `from_checkpoint()` 恢复均得到完整结果且无重复执行。
  - `test_eager_cancel_in_first_map_unit_stops_batch_admission`：验证 `eager_task_factory` 下首个 `Map` Unit 触发 `cancel()` 后立即停止后续 Unit 与同批 `peer` 节点准入（仅创建 `start` 与首个 `mapped` Unit 两个 `_run_slot` Task）。
  - `test_default_asyncio_map_concurrency_and_pause_remain_unchanged`：验证默认 `asyncio` 调度下 `Map(max_concurrency=2)` 正常并发准入、暂停收敛与恢复完成行为不变。
- **问题 2（6 项，位于 [test_correctness_runtime.py](../../tests/test_correctness_runtime.py)）**
  - `test_cancel_in_operator_call_started_skips_handler_execution`（5 组参数：`entry`、`async-entry`、`continuation`、`map`、`stream`）：验证 `OperatorCallStarted` 回调触发立即取消后，业务 Handler、`Reducer`、`OutputBinding`、下游 `Condition` 及 `chunk` User Event Mapper 调用次数均为 `0`；最终状态为 `cancelled`、`errors == ()`、`outputs == {}`、`context == {}`；`RuntimeAPI` 借用的 `bindings` 对象通过 `weakref` 验证正常释放；事件序列严格包含一次 `OperatorCallStarted` -> `OperatorCallCancelled(reason="invocation_cancelled")` -> `NodeCancelled` -> `InvocationCancelled`，无重复结束事件、无 `OperatorCallFailed` 或 `Retry` 触发，`Map` 场景下不启动其余 Unit。
  - `test_pause_in_operator_call_started_finishes_current_segment_only`：验证在 `OperatorCallStarted` 回调中触发 `pause()` 时，已发出开始事件的当前 Segment 正常完成（`OperatorCallCompleted`），其余 Unit 留在队列并在后续 `run()` 中完成，确保未将 `pausing` 与 `cancelling` 混同。
- **问题 3（13 项，位于 [test_subworkflow.py](../../tests/test_subworkflow.py)）**
  - `test_subworkflow_invalid_endpoints_cannot_resolve_outside_their_scope`（11 组参数：`parent-source`、`parent-target`、`ancestor-source`、`ancestor-target`、`sibling-expanded`、`sibling-prefix`、`self-prefix-target`、`self-prefix-source`、`self-prefix-duplicate-pair`、`ancestor-self-prefix-leaf`、`ancestor-self-prefix-middle`）：覆盖子工作流非法 `source` / `target` 与父节点同名、三层嵌套与根祖先节点同名、兄弟 `SubWorkflow` 显式路径与前缀拼接碰撞、单层与多层自挂载前缀碰撞（含无同对直连边的静默通过场景及已有直连边的错误码漂移场景）；全部稳定失败并断言 `code == "EDGE_ENDPOINT_UNKNOWN"`。
  - `test_local_slash_node_matching_mount_prefix_remains_valid`：验证在 `SubWorkflow("a", ...)` 内真实声明含斜杠的局部节点 `Node("a/end")` 时，局部边 `Edge("ok", "entry", "a/end")` 仍正常命中 `frame.endpoints` 编译为 `("a/entry", "a/a/end")` 并正确执行。
  - `test_valid_explicit_expanded_refs_and_pruned_invalid_branches_preserved`：验证外层对子工作流内部合法显式 expanded ID（`sub/keep_end`）的入边与出边连接正常编译与运行，同时子工作流内不可达死分支引用外层同名节点 `missing` 时仍按既有可达裁剪规则被安静裁掉。

## 6. 修复前后测试结果

本地验证环境：Linux x86_64，CPython 3.12.16，`uv 0.13.12`，从仓库根目录按 `uv` 工作流执行。

| 阶段 / 检查项 | 命令 / 范围 | 结果 |
| --- | --- | --- |
| 首轮修复前复现（基线 `c34ed09`） | 对首轮新增 19 项回归测试运行 `uv run pytest` | **16 failed, 3 passed**（16 项缺陷复现全部按预期失败，3 项对照通过） |
| 补充修复前复现（基线 `f48bff8`） | 对新增 6 项自挂载前缀碰撞及合法斜杠节点测试运行 `uv run pytest` | **5 failed, 1 passed**（5 项自挂载前缀碰撞全部复现失败，合法斜杠节点对照通过） |
| 最终修复后新增回归（`5fde2e5`） | 全部新增 25 项回归测试 | **25 passed** |
| SubWorkflow 与 Compiler 套件（`5fde2e5`） | `test_subworkflow.py`、`test_compiler.py`（`-W error::RuntimeWarning`） | **100 passed**（0.38s） |
| Core 与 Workspace 全量（`5fde2e5`） | `uv run pytest -W error::RuntimeWarning` | **924 passed**（4.85s） |
| 隔离包测试（无可选 Pydantic） | `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest -W error::RuntimeWarning packages/autoagent-core/tests` | **919 passed, 5 skipped**（4.77s） |
| 隔离包测试（含可选 Pydantic） | 上述隔离命令附加 `--with 'pydantic>=2.11,<3'` | **924 passed**（4.85s） |
| 代码规范与格式 | `uv run ruff check .`、`uv run ruff format --check .`、`git diff --check` | **全部通过**（96 个 Python 文件格式一致） |
| 包构建检查 | `uv build --package autoagent-core` | **sdist 与 wheel 构建成功** |
| 跨平台 GitHub Actions CI（`5fde2e5`） | [Core Cross-Platform Tests #52070666572](https://github.com/lilislight/autoagent-next/actions/runs/52070666572) | **三平台全部通过**：[Ubuntu (`ubuntu-latest`)](https://github.com/lilislight/autoagent-next/actions/runs/52070666572/job/161004531891) **924 passed**（5.25s）、[macOS Intel (`macos-15-intel`)](https://github.com/lilislight/autoagent-next/actions/runs/52070666572/job/161004531855) **924 passed**（15.64s）、[Windows (`windows-latest`)](https://github.com/lilislight/autoagent-next/actions/runs/52070666572/job/161004531664) **924 passed**（8.13s）且 5 轮计时回归（每轮 **25 passed**）全部通过 |

**未执行的验证说明**：本次属于局部边界与重入条件修复，未重跑完整历史性能 Benchmark 套件；仓库现有 CI 矩阵覆盖 `ubuntu-latest`、`macos-15-intel`、`windows-latest`（Python 3.12），未包含 macOS ARM64 或更高 Python 次版本 runner。

## 7. 是否影响既有公开契约及正常执行路径

- **公开契约**：未新增或修改任何公共 API、配置项、异常类型、错误码、事件类型或 Checkpoint 数据结构；展开后的合法 `Node.id`、`Edge.id`、`WorkflowIR.groups` 及 Hook 局部身份均保持不变；`execute_segment()` 的新增参数为末尾可选内部参数，兼容现有位置参数调用与测试桩。
- **正常执行路径与性能**：
  - `_admit_segments()` 仅在既有循环条件上读取已在内存中的 `state.observation.status`，不引入 `asyncio.sleep(0)`、额外锁或额外 Task，默认 `asyncio` 事件循环下的批处理与 `Map(max_concurrency=...)` 并发度完全不变。
  - `_run_slot()` 在 `runtime_event_level` 为 `off` 或 `basic`（`call is None`）时不分配 `aborted` 闭包，`execute_segment()` 仅做一次 `aborted is not None` 指针判空；在 `standard` / `full` 下每个 Slot 仅创建一次轻量闭包并在 `call.start()` 后做一次布尔检查。
  - 无 `SubWorkflow` 的普通 `Workflow` 仍直接跳过 `expand()`；含 `SubWorkflow` 的图仅在编译期 `_AuthoredEdge` 上多维护两个布尔标志，运行期无任何额外开销。

## 8. 未解决问题或其他独立发现

- **确认无新增未解决缺陷**：本次修复范围内未发现其他需要扩围处理的独立运行时或编译器正确性问题。
- **只读设计/验收文档同步提示（供后续 Plan / Review Agent 参考）**：历史文档 [PHASE5-REVIEW.md](../reviews/PHASE5-REVIEW.md) §4 R1 与 [ROADMAP.md](../ROADMAP.md) §7 曾记录“`expansion._endpoint` 对无法在当前定义层及其展开范围解析的 ID 保留原始字符串……未来有具体需求/缺陷时补充验证及明确契约”。本次按需求明确将该跨层意外连接行为收紧为编译期 `EDGE_ENDPOINT_UNKNOWN`。遵照仓库 `AGENTS.md` 权限规则及本次约束，未修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`docs/requirements/` 与 `docs/reviews/`；负责人验收后可由 Plan / Review Agent 视需要同步说明。

## 9. 最终提交 SHA

| 提交对象 | Git SHA / Tree SHA |
| --- | --- |
| 审查基线提交 | `c34ed09d833b644d787a3f78c965b806b7a9c869` |
| 首轮修复代码与回归测试提交 | `f48bff8d49537b8db40b50255ce9a07d3bcd0eb0` |
| 最终修复代码与回归测试提交（含自挂载前缀碰撞修复，已通过三平台 CI） | `5fde2e5ebfb10a86bd7a6295ec45fbdb906a2848` |
| 最终修复后 `packages/autoagent-core/src` Tree | `7da7c6791630ba669b1fb46f5004f72a321143d1` |
| 最终修复后 `packages/autoagent-core/tests` Tree | `b44e34eb7c152575ab61bce7a3b1ad58363d9ad4` |

> 注：因 Git 提交无法在被跟踪文件内自包含自身哈希，且报告需记录最终修复提交的实测三平台 CI 结果，本报告按仓库惯例在修复提交 `5fde2e5ebfb10a86bd7a6295ec45fbdb906a2848` 验证完成后作为紧随其后的独立文档提交推送至 `core-dev`（不改动生产源码与测试树）。
