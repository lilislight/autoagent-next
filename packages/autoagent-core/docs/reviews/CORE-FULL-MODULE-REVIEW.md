# AutoAgent Core — Core Simplification 验收后全模块深度代码审查

## 1. 审查范围、基线与证据说明

* **仓库与分支**：`lilislight/autoagent-next`，`core-simplification` 分支。
* **审查提交**：`e258d21e9dcab59b0a739887627935ba439ac93c`（生产源码树与已验收提交 `e7389ed9f047ca730efd3c7694a3014c485d4062` / `cd63a6eae8f82cf5bead0d1ee100e2b08111a280` 一致）。
* **审查依据**：[AGENTS.md](../../../AGENTS.md)、[DESIGN.md](../DESIGN.md)、[DECISIONS.md](../DECISIONS.md)、[ROADMAP.md](../ROADMAP.md) 及对应源码与行为测试。
* **覆盖模块**：
  * `scheduler/`（`loop.py`、`quiescence.py`、`dag.py`、`models.py`、`overlay.py`）
  * `runtime/`（`runtime.py`、`state.py`、`result.py`）及事件录制（`events.py`、`_event_recording.py`、`_user_event_recording.py`）
  * `compiler/`（`compiler.py`、`graph.py`、`ir.py`）与 `contract.py`
  * `executor/`（`unit.py`、`node.py`、`hooks.py`）与 `suspension.py`
* **证据与限制声明**：
  * 本次结论基于对上述固定提交源码、文档及测试文件的**静态走读与边界推演**，**未在本地环境运行 `pytest`、`ruff` 或动态复现脚本**。
  * 依据 `AGENTS.md` §3 与 §4，下文严格区分**静态确认缺陷（需本地复现并修复）**、**需项目负责人确认的语义对齐/提议变更**与**可选改进/结构隐患**。审查建议本身不构成对既定设计语义的修改授权；涉及语义边界选择或启动 Phase 4.4 前置清理的事项，须经项目负责人确认后再实施。

### 总体评估

`core-simplification` 整体实现克制、清晰，与 [DESIGN.md](../DESIGN.md) 的契约一致性较高。`compiler/graph.py`、`compiler/ir.py`、`scheduler/dag.py`、`runtime/result.py`、`suspension.py` 以及数据驻存释放机制经核验均较稳健。

本次发现的有效问题主要集中在三个高复杂度交汇带：
1. **共享 Header 兄弟循环 + `continue_running_branch` 混合失败**（含 2 项 P0 级崩溃/死锁缺陷）；
2. **双轨同步事件回调中的重入控制**（`OperatorCallSuspended` / `SuspensionResponded` 内同步 `respond()` / `pause()` / `run()`）；
3. **可调用对象与流式执行协议边界**（`functools.partial` 包装对象、流式 `RuntimeAPI` 隔离与关闭/异常归类）。

---

## 2. 问题总览

| 编号 | 严重度 | 模块 | 标题 | 性质 |
| --- | --- | --- | --- | --- |
| R1 | **P0** | `scheduler/loop.py` | `_finalize_boundaries` 未优先结算失败 Scope 且 `_has_open_sibling` 忽略失败兄弟，触发未捕获 `RuntimeError` | 静态确认缺陷 |
| R2 | **P0** | `scheduler/loop.py` | 活跃迭代内“本循环边失败 + 兄弟切换边选中”误判 `independent_sibling`，引发 `WorkflowStalled` 与边界泄漏 | 静态确认缺陷 |
| R3 | **P1** | `scheduler/loop.py`、`runtime/state.py` | 共享 Header 首轮兄弟入边失败后，后续切换或退出复活已失败下游 Loop 或引发 `WorkflowStalled` | 静态确认缺陷（含语义对齐） |
| R4 | **P2** | `scheduler/loop.py` | 共享 Header `direct_source_edges` 误豁免 `False` 直接出口，破坏失败依赖阻断 | 静态确认缺陷 |
| R5 | **P2** | `scheduler/loop.py` | 嵌套 Scope 失败传播丢失跨层已选出口，外层漏报 `LOOP_BACK_EXIT_CONFLICT` | 静态确认缺陷 |
| R6 | **P3** | `scheduler/loop.py`、`quiescence.py` | 单 `SchedulerDelta` 内重复产出兄弟出口 `EdgeResolution`、根 Scope 失败 Join 校验不对称与 `revived` 死路径隐患 | 结构隐患 / 可选改进 |
| R7 | **P1** | `runtime/runtime.py` | `OperatorCallSuspended` 回调同步重入 `respond()` 导致 `UserEvent` 因果倒置（先 `responded` 后 `suspended`） | 静态确认缺陷 |
| R8 | **P1** | `runtime/runtime.py` | `Invocation.resume()` 在非活跃态声明 drive 前触发事件回调，暴露 `pause()`/`run()` 重入竞争窗口 | 静态确认缺陷 |
| R9 | **P1** | `runtime/runtime.py` | 同步 `Invocation.respond()` 在无 running event loop 时抛出原生 `RuntimeError` 而非 `InvocationControlError` | 静态确认缺陷 |
| R10 | **P2** | `runtime/runtime.py`、`state.py`、`executor/unit.py` | 流式 `chunk` 事件消耗超时预算、`_run_slot` `cancelling()` 误吞异常、关 Scope 全表扫描及非活跃态取消清理对称性 | 待对齐风险 / 可选改进 |
| R11 | **P1** | `contract.py` | `inspect_callable` 对 `functools.partial` 包装的可调用对象漏解 `.__call__`，丢失 `async`/`generator` 身份 | 静态确认缺陷 |
| R12 | **P1** | `compiler/compiler.py` | `_handler` 拒绝带默认值的 `KEYWORD_ONLY` 参数，导致关键字绑定 `partial(fn, k=v)` 与可选关键字参数方法无法编译 | 提议变更（需负责人确认） |
| R13 | **P1** | `executor/unit.py` | `StreamReducer` 与流式 `UserEvents(chunk)` 回调期间未屏蔽 `RuntimeAPI.current()`，且错误阶段被覆写 | 静态确认缺陷 |
| R14 | **P1** | `executor/unit.py` | 同步流优先调用 `await aclose()`；`__iter__`/`__aiter__` 内业务 `TypeError` 被误判为不可重试 `operator_contract` | 静态确认缺陷 |
| R15 | **P2** | `executor/unit.py`、`executor/hooks.py` | `StreamReducer` 动态同步契约违规在超期后被误重分类为可重试 `UnitTimeoutError` | 静态确认缺陷 |
| R16 | **P2** | `compiler/compiler.py`、`executor/unit.py` | 节点级 Hook 编译错误缺失 `Node ID`；流式 `Iterable` 每轮 Attempt 被调用两次 `__iter__`/`__aiter__` | 可选改进 / 诊断增强 |

---

## 3. Scheduler 模块审查发现

### R1（P0 / 静态确认缺陷）— `_finalize_boundaries` 结算顺序依赖边 ID 字典序并触发 `RuntimeError`

* **位置**：`src/autoagent/core/scheduler/loop.py`（`_finalize_boundaries`、`_has_open_sibling`、`_finalize_failed_scope`、`_try_target`）
* **问题分析**：
  * `_finalize_boundaries` 按 `(len(scope), region_id)` 降序遍历待结算边界，未将失败 Scope 排在同层休眠 Scope 之前；
  * `_has_open_sibling` 仅检查 `state.activated_scopes` 与 `self.planned_active`，忽略了尚未关闭的 `state.failed_scopes` 与 `self.failure.scopes`。
* **最小复现路径**（`failure_policy="continue_running_branch"`）：
  1. 共享 Header `H` 有两个兄弟循环：`L1 = {H, A}`（Back Edge ID 为 `"z_back"`，出口 `A -> join`）与 `L2 = {H, B}`（Back Edge ID 为 `"a_back"`，出口 `B -> end_b`）；`start -> H`、`start -> join`（无条件）。
  2. `H` 在父 Scope `()` 中运行：`H -> A` 返回 `False`（生成休眠边界 `((z_back, 1),)`），`H -> B` Condition 抛出异常（将 `((a_back, 1),)` 标记失败）。
  3. `_finalize_boundaries` 按字典序先处理 `"z_back"`，`_has_open_sibling` 返回 `False`，休眠 `L1` 抢先将 `A -> join` 以 `skipped` 发布到 `()`，驱动 `join` 在 `propagate()` 中变为 `ready` 并消费入边。
  4. 下一轮 `_finalize_boundaries` 处理失败的 `"a_back"`，`_finalize_failed_scope` 将兄弟出口 `A -> join` 以 `failure="condition"` 再次解析，导致 `_try_target("join", ())` 抛出未捕获 `RuntimeError("Occurrence ('join', ()) received a failure after activation.")`（Core 内部缺陷崩溃）。仅将两 Back Edge ID 名称互换即可规避崩溃。
* **修复方案**：
  1. `_has_open_sibling` 同时计入 `self.state.failed_scopes` 与 `self.failure.scopes` 中未关闭的兄弟 Scope，阻止休眠兄弟在存在待结算失败兄弟时提前结算；
  2. `_finalize_boundaries` 排序键改为优先结算失败 Scope（例如按 `(len(scope), is_failed, region_id)` 降序）。
* **验收要点**：使用上述拓扑分别测试 `("z_back", "a_back")` 与 `("a_back", "z_back")` 两种命名，确认结果完全一致：`join` 因失败依赖不执行，Invocation 仅记录 `H -> B` 的 `condition` 错误，无 `RuntimeError` 或状态残留。

---

### R2（P0 / 静态确认缺陷）— 活跃循环内“本循环失败 + 切兄弟选中”误判 `independent_sibling` 导致 `WorkflowStalled`

* **位置**：`src/autoagent/core/scheduler/loop.py`（`resolve_outgoing`、`_finalize_failed_scope`）
* **问题分析**：
  * 当共享 Header `H` 运行在活跃兄弟迭代 `((b1, 2),)` 中，同时发生 `H -> A`（本循环边）Condition 失败与 `H -> B`（切兄弟边）返回 `True` 时：
    1. `resolve_outgoing` 将 `_target_scope(H -> B, ((b1, 2),))` 计算出的 `((b2, 1),)` 写入 `failure.entered_scopes`，并在处理 `H -> A` 时以 `sibling_entry=True` 在 `L2` 上提前写入边界 `(b2, ((b2, 1),), H -> A, None)`；
    2. 但 `H -> B` 本身属于当前活跃 `((b1, 2),)` 的边界（`_boundary_scope` 非空），只挂在 `((b1, 2),)` 上而未真正激活 `B`；
    3. `A` 失败后 `((b1, 2),)` 被标记失败并丢弃其上的 `H -> B` 边界，但 `_finalize_failed_scope` 仍命中 `edits.entered_scopes` 而误判 `independent_sibling = True`，跳过 `L2` 的关闭与出口失败传播。
* **最小复现路径**（`failure_policy="continue_running_branch"`）：
  1. `H` 共享兄弟 `L1 = {H, A}`（`b1`）与 `L2 = {H, B}`（`b2`，出口 `B -> join_b`）；外部直连 `start -> H`、`start -> join_b`。
  2. 第 1 轮 `H` 进入 `L1`，`A` 沿 `b1` 回到 `H`（`((b1, 2),)`）。
  3. 第 2 轮 `H` 中 `H -> A` 抛异常、`H -> B` 返回 `True`。
  4. 结果：`state.boundaries` 永久残留 `(b2, ((b2, 1),), H -> A, None)`，`join_b` 等待 `B -> join_b` 永远无解，`check_quiescence` 误报 `WorkflowStalled`。
* **修复方案**：
  * `resolve_outgoing` 仅对在当前 `source_scope` 下**可直接进入**（非当前活跃 Scope 退出边界）的选中边记录 `entered` / `entered_at_header`；
  * `_finalize_failed_scope` 判定 `independent_sibling` 时以兄弟 Scope **实际存在活跃工作**（`activated_scopes` 或 `planned_active`）为准，不以乐观推测的 `entered_scopes` 为准，并避免为未真正激活的目标兄弟预埋边界。
* **验收要点**：复现上述第 2 轮混合路由场景，确认不触发 `WorkflowStalled`，`join_b` 不运行，终态前 `state.boundaries` 与 `state.resolutions` 均已清空。

---

### R3（P1 / 静态确认缺陷，需对齐语义）— 共享 Header 首轮兄弟入边失败后复活已关闭下游 Loop 或触发 `WorkflowStalled`

* **位置**：`src/autoagent/core/scheduler/loop.py`（`resolve_outgoing`、`_finalize_boundary`、`_is_failed`）、`src/autoagent/core/runtime/state.py`（`_retire_failed_root`）
* **问题分析**：
  * 首轮 `H`（在 `()` 中）选中健康兄弟 `H -> A (True)` 且兄弟入边 `H -> B` Condition 失败时，`resolve_outgoing` 一方面立即使 `L2` 失败关闭并把 `L2` 出口失败传播给下游循环 `L_next`（若 `L_next` 为多入边 Header，记录到 `loop_failed_entries` 并在另一分支完成后清空删除），另一方面仍在 `L1` 边界埋入了 `H -> B (None)`。
  * 由于 `failed_loop_roots` 仅记录 `scope == ()` 的节点，已失败关闭的 `((b_next, 1),)` 在 `RuntimeState` 中不留痕迹：
    * **分支 A（`L1` 第 2 轮切回 `L2`）**：`B` 正常执行并选中 `B -> H_next`；若 `H_next` 单入边，已失败关闭的 `L_next` 被重新激活执行（其出口若已在 `failed_loop_roots` 中则静默丢失）；若 `H_next` 双入边且外部入边已完成并被丢弃，触发 `WorkflowStalled`。
    * **分支 B（`L1` 第 1 轮直接退出）**：`_finalize_boundary(L1)` 解析预埋的 `H -> B (None)`，复活休眠 `L2` 并再次向下游发出 `None`，在双入边 `H_next` 处泄漏无法消费的幽灵 resolution。
* **修复方案（需与负责人对齐语义选择）**：
  * **方案 1（推荐，贴合失败依赖不可逆原则）**：在当前父 Scope 下，一旦兄弟 `L2` 因入口失败关闭，记录其在该父 Scope 下的已失败状态；同族健康兄弟 `L1` 退出时不向已失败兄弟回放 `H -> B (None)`，后续迭代也不允许再经 `H -> B` 复活已失败关闭的兄弟（或对下游受影响循环入口保留父 Scope 维度的失败记录直至父 Scope 关闭）。
  * **方案 2**：只要同族尚有健康兄弟 `L1` 活跃，延后 `L2` 外部出口的失败传播，直到整个兄弟族在父 Scope 结算。该方案会改变 Phase 4.1 已有“首轮即传播失败依赖”的行为，影响面更大，不推荐作为默认修复。
* **验收要点**：覆盖单入边与双入边下游循环 `L_next` 两种拓扑，分别验证 `L1` 立即退出与 `L1` 第 2 轮切向 `L2` 的结算与状态清空。

---

### R4（P2 / 静态确认缺陷）— 共享 Header `direct_source_edges` 误豁免 `False` 直接出口

* **位置**：`src/autoagent/core/scheduler/loop.py`（`resolve_outgoing`、`_finalize_failed_scope`）
* **问题分析**：
  * `resolve_outgoing` 对所有 `_boundary_scope(edge, source_scope)` 为空的出边无条件加入 `failure.direct_source_edges`，包含 `selected=False` 的未选中边。
  * 当 `H` 在父 Scope `()` 未进入任何兄弟循环、`H -> A` Condition 失败、`H -> B` 返回 `False`、且 `H -> join` 返回 `False` 时，由于存在合法循环路径 `H -> A -> H -> join`，`H -> join` 实际受到 `H -> A` 失败影响，应由失败边界传播 `failed` 阻断 `join`；但当前将其当作正常 `skipped` 提前发布，导致 `join` 带着不完整依赖被误放行执行（与单循环行为不一致）。
* **修复方案**：仅在 `selected is True` 时将直接出口加入 `failure.direct_source_edges`；当 `H` 在父 Scope 存在失败的循环入边且未选中直接出口时，由 `_finalize_failed_scope` 统一处理未选中的 `H` 出口（已有健康兄弟时仍由 `dormant_with_independent_sibling` 保留给健康兄弟后续决策）。

---

### R5（P2 / 静态确认缺陷）— 嵌套 Scope 失败传播丢失跨层已选出口

* **位置**：`src/autoagent/core/scheduler/loop.py`（`_finalize_failed_scope`）
* **问题分析**：
  * 当外层 `L_outer` 已由并行分支选中 `outer_back = True`，内层 `L_inner` 同时存在 Condition 失败与另一分支确认选中的跨层出口 `work -> end`（同时离开 `L_inner` 与 `L_outer`）时，`_finalize_failed_scope(L_inner)` 仅校验内层后便以 `activation=None` 向上传播，未把已确认选中的跨层出口 ID 记入 `L_outer` 的 `failed_scope_choices`。外层结算时漏报真实 `LOOP_BACK_EXIT_CONFLICT`。
* **修复方案**：在 `_finalize_failed_scope` 中，若 `choices.condition_failed` 为 `True`，将 `choices.edge_ids` 中对 `parent_scope` 仍构成有效边界（如跨层退出外层循环）的边 ID 同步合并进 `parent_scope` 的 `_edit_failed_boundary_choices`。

---

### R6（P3 / 结构隐患与可选改进）— 重复 `EdgeResolution`、根 Scope 静止期对称性与 `revived` 路径

* **位置**：`src/autoagent/core/scheduler/loop.py`（`_finalize_boundary`、`_try_target`）、`src/autoagent/core/scheduler/quiescence.py`
* **观察点**：
  1. **兄弟出口双重解析**：`_finalize_boundary` 在 `siblings and not entered_siblings` 时，既通过 `values[1:]` 解析 `H -> sibling (None)` 触发休眠兄弟生成出口 `None`，又在末尾手工再解析一遍兄弟出口，导致单个 `SchedulerDelta.resolutions` 出现重复项。当前依赖 `RuntimeState.apply` 字典覆写掩盖，但在 Phase 4.4 增量 State Operation 录制中会产生冗余记录，建议在进入 Phase 4.4 前消除重复解析。
  2. **根 Scope 失败 Join 静止期检查不对称**：纯 DAG（`dag.py`）通过 `dag_failed_inputs` 在 `quiescence.py` 中核验挂起分支是否可达剩余入边；含循环图（`loop.py`）根 Scope 非 Header 失败 Join 仅入 `failed_loop_roots`，缺少对等缺失检测。
  3. **`revived` 覆盖风险**：若某 `skipped` 节点曾向未结算 Join 发出 `None` 解析随后被 `revived` 且选中该边，`_add_resolution` 会触发 `RuntimeError("Edge Resolution ... resolved twice.")`。建议复核 `revived` 是否仍需支持，若保留则允许覆盖未消费的 `skipped` 解析，否则移除死代码。

---

## 4. Runtime 与双轨事件模块审查发现

### R7（P1 / 静态确认缺陷）— `OperatorCallSuspended` 同步重入 `respond()` 导致 `UserEvent` 因果倒置

* **位置**：`src/autoagent/core/runtime/runtime.py`（`_run_slot`、`_accept_responses`）
* **问题分析**：
  * `_event_recording.py` 明确支持同步 Sink 在收到 `OperatorCallSuspended` 时直接调用 `invocation.respond(...)`。
  * 当 `runtime_event_enabled=True` 且 `user_event_enabled=True`（内置 `LoggingEventSink()` 默认开启两者）时，`_run_slot` 先调用 `_record_suspension` 发射 `OperatorCallSuspended`，再调用 `user_events.map(suspend_mapper, "suspended", ...)`。
  * 若 Sink 在 `OperatorCallSuspended` 中同步调用 `invocation.respond({sid: val})`，`_accept_responses` 会立刻发射 `UserEvent(phase="responded", sequence=k)`，待回调返回后 `_run_slot` 才发射 `UserEvent(phase="suspended", sequence=k+1)`，同一 `suspension_id` 出现先响应后挂起的因果倒置。
  * 注意不能简单调换发射顺序，否则在 `UserEvent(suspended)` 中同步 `respond()` 时既会反向倒置 `RuntimeEvent`，还会因 `trace.save_progress` 尚未执行而在 `accept_response()` 中触发 `TypeError`/`KeyError`。
* **修复方案**：
  1. 将 `trace.save_progress(unit.index, segment_index + 1)` 提前到 `_suspend` 后、任何事件回调发射之前；
  2. 引入轻量重入缓冲（或派发队列）：在发射 `OperatorCallSuspended` 与 `UserEvent(suspended)` 期间若同步重入了 `_accept_responses`，待挂起通知完成后再按因果顺序 flush 对应 `SuspensionResponded` 与 `UserEvent(responded)`。

---

### R8（P1 / 静态确认缺陷）— `Invocation.resume()` 在非活跃态接管 drive 前暴露重入竞争窗口

* **位置**：`src/autoagent/core/runtime/runtime.py`（`Invocation.resume`、`_accept_responses`）
* **问题分析**：
  * 在 `paused` / `suspended` 状态调用 `await invocation.resume(responses)` 时，`_accept_responses` 会先移除挂起并同步触发 `SuspensionResponded` 与 `UserEvent(responded)`，此时 **`self._active` 仍为 `None`、`state.observation.status` 仍为原停驻态**。
  * 在 Python 3.12+ 启用 `asyncio.eager_task_factory` 时，若事件 Sink 回调同步创建控制任务：
    * 创建 `asyncio.create_task(invocation.pause())`：`pause()` 立即同步完成并转入 `paused`；回到 `resume()` 后，由于 `self._terminal is None` 且 `self._active is None`，`resume()` 直接执行 `await self._drive(...)`，**静默覆写刚接受的 `pause()` 并继续推进执行**。
    * 创建 `asyncio.create_task(invocation.run())`：若该 `run()` 同步停驻到新 `suspended`，控制权回到 `resume()` 后会再次进入 `_drive()`，发出多余的 `InvocationResumed` + `InvocationSuspended`。
* **修复方案**：
  * 当 `resume()` 在非活跃态通过批量校验后，在触发 `SuspensionResponded` / `responded` 外部回调前即声明 drive 所有权（或先进入 `_drive` 状态转换再发射响应接受事件），消除“已接受响应但尚未持有 `_active`”的窗口。

---

### R9（P1 / 静态确认缺陷）— 同步 `Invocation.respond()` 在无 running event loop 时违反异常契约

* **位置**：`src/autoagent/core/runtime/runtime.py`（`Invocation._admit`）
* **问题分析**：
  * `DESIGN.md` §8.2 / §9 要求所有非法控制调用均抛出 `InvocationControlError`。
  * `respond()` 为同步方法，当在无运行中事件循环的上下文对 `paused` / `suspended` / `running` 态 Invocation 调用 `respond()` 时，`_admit` 中的 `asyncio.get_running_loop()` 抛出 Python 原生 `RuntimeError`，未被转换为 `InvocationControlError`。
* **修复方案**：在 `_admit` 中捕获 `RuntimeError` 并转抛 `InvocationControlError(f"Cannot {operation} without a running event loop.") from exc`。

---

### R10（P2 / 待对齐边界与可选改进）— Runtime 与 State 边界细节

* **R10a（流式 `UserEvents(chunk)` 耗时穿透超时预算与 `execution_ns`）**：
  * `executor/unit.py:_reduce` 中的 `on_chunk(chunk)` 在 `async with timer:` 块内执行，同步慢 Sink 会消耗 `TimeoutPolicy` 预算并计入 `OperatorCallCompleted.timing.execution_ns`（而其余阶段 `UserEvent` 均在预算之外）。
  * **建议**：在 `DESIGN.md` §6.5 / §12.3 明确协作式事件循环下同步 `chunk` 回调的计时归属，或将 `on_chunk` 耗时从 `CallTrace` 的 `execution_ns` 中剥离。
* **R10b（`_run_slot` 的 `asyncio.current_task().cancelling()` 误吞用户异常）**：
  * `runtime/runtime.py:_run_slot` 的 `except ExecutionFailure` 分支中，除 `execution.abandoned` 与 `status == "cancelling"` 外还检查了 `asyncio.current_task().cancelling()`。若异步 Operator 自行触发过 `current_task().cancel()`、捕获 `CancelledError` 却未 `uncancel()` 即抛出业务异常，会被静默 `return` 并最终引发误导性的 `WorkflowStalled`。
  * **建议**：移除该多余条件，或改为检查 `asyncio.current_task() in drive.cancelled`。
* **R10c（关 Scope 全表扫描与 `cancel()` 非活跃态清理对称性）**：
  * `RuntimeState.apply` 在 `closed_boundaries` 非空时会对 `self.boundaries`、`self.resolutions`、`self.loop_failed_entries` 做 `tuple(...)` 全表拷贝扫描，在“宽 Fan-out Join + 独立高频循环”下存在可避免的线性扫描成本（可在空表时短路，或结合 Phase 4.4 为带 Scope 条目建轻量索引）。
  * `Invocation.cancel()` 的 `drive is None` 分支未调用 `state.clear_context()`（与 `_cleanup()` 不对称），建议补齐以确保发射 `InvocationCancelled` 前两条路径状态一致。

---

## 5. Compiler 与 Executor 模块审查发现

### R11（P1 / 静态确认缺陷）— `inspect_callable` 对 `functools.partial` 包装的可调用对象漏解 `.__call__`

* **位置**：`src/autoagent/core/contract.py`（`inspect_callable`）
* **问题分析**：
  * 当前实现对 `isinstance(handler, functools.partial)` 仅做单层 `target = handler.func`，未继续检查 `target` 是否为可调用类实例（或嵌套 `partial`）。
  * 当传入 `functools.partial(AsyncCallable(), 1)`、`partial(GenCallable(), 1)` 或 `partial(partial(async_fn, 1), 2)` 时：
    1. 异步 Operator 的 `is_async` 误判为 `False`，运行期直接报 `operator_contract`；
    2. 无返回注解生成器 Operator 的 `stream_kind` 误判为 `None`；
    3. 异步/生成器可调用对象经 `partial` 包装后绕过编译期 `_hook` 同步校验；
    4. `resolve_annotation(target, ...)` 丢失 `__call__` 方法自身的 `__globals__`。
* **修复方案**：循环解开所有嵌套 `functools.partial`，再对非 routine、非 class 的 `target` 取 `target.__call__`（与 `events.py:_check_sink_method` 保持一致）。

---

### R12（P1 / 提议变更，需项目负责人确认）— `_handler` 拒绝带默认值的 `KEYWORD_ONLY` 参数

* **位置**：`src/autoagent/core/compiler/compiler.py`（`_handler`）
* **问题分析**：
  * `_handler` 拒绝签名中包含任意非 `POSITIONAL_ONLY` / `POSITIONAL_OR_KEYWORD` 的参数。
  * 在 Python 中，`inspect.signature(functools.partial(fn, scale=2))` 会将已绑定关键字参数保留为**带默认值的 `KEYWORD_ONLY` 参数**；此外常规方法如 `async def ainvoke(self, req: LLMRequest, *, timeout: float | None = None)` 也带可选关键字参数。当前二者均会被编译拒绝（尽管 `contract.py` 注释假设支持 `partial`，且 `_hook` 的 `signature.bind` 天然支持）。
* **建议方案（需确认）**：
  * 在严格保持“Entry 0/1 位置参数、Continuation 2 位置参数、不引入多参数解包”协议的前提下，允许签名末尾存在**全部带有默认值**的 `KEYWORD_ONLY` 参数（仍拒绝无默认值关键字参数、`*args` 与 `**kwargs`）。
  * 因涉及放宽当前静态签名校验集合，建议经项目负责人确认后再实施，并补充 `partial(fn, k=v)` 及可选关键字参数方法的编译与执行测试。

---

### R13（P1 / 静态确认缺陷）— `StreamReducer` 与流式 `UserEvents(chunk)` 期间未隔离 `RuntimeAPI`

* **位置**：`src/autoagent/core/executor/unit.py`（`execute_segment`、`_reduce`、`_reducer_call`）
* **问题分析**：
  * `execute_segment` 在整个 `_invoke`（含 `_reduce`）期间保持 `access.streaming = True`，导致 `StreamReducer.initial` / `add` / `finish` 以及 `UserEvents(chunk=...)` mapper/Sink 内调用 `RuntimeAPI.current()` 均会成功获取当前 Segment 的 `RuntimeAPI`（违背 `DESIGN.md` §9 仅限活跃 Operator Segment 自身使用的隔离边界，且与 `InputMapping`、`OutputBinding`、`Condition`、`Aggregation` 及其他阶段 `UserEvent` 不一致）。
  * 更进一步，若 Reducer 内调用 `RuntimeAPI.current().suspend(...)`，抛出的 `_RuntimeAPIError` 会经 `_reducer_call` → `_handler_failure(exc, "stream_reducer")` 将 `phase` 覆写为 `"suspension_contract"`，掩盖错误来源于 `stream_reducer`。
* **修复方案**：在 `_reduce` 调用 `reducer.initial`/`add`/`finish` 及 `on_chunk` 前临时置 `access.streaming = None`（并在 `finally` 恢复为 `True`），将 `RuntimeAPI` 作用域严格限制在流式 Handler 与迭代器拉取/关闭期间。

---

### R14（P1 / 静态确认缺陷）— 同步流误调 `await aclose()` 与 `__iter__`/`__aiter__` 业务 `TypeError` 误分类

* **位置**：`src/autoagent/core/executor/unit.py`（`_invoke`、`_close_stream`）
* **问题分析**：
  1. **`_close_stream` 不区分流类型**：同步流返回同时带 `close()` 与 `aclose()` 的双协议对象时，会优先 `await aclose()` 而非 `close()`；若 `aclose` 非无参异步方法会在正常耗尽后引发错误。
  2. **`__iter__`/`__aiter__` 内业务 `TypeError` 被篡改**：`_invoke` 捕获 `iter(result)` / `aiter(result)` 的全部 `TypeError` 并改写为 `ExecutionFailure("operator_contract", ContractError(...))`。若合法自定义 `Iterable`/`AsyncIterable` 在 `__iter__`/`__aiter__` 方法体内因业务逻辑抛出 `TypeError`，会被误判为不可重试的契约错误，导致 `RetryPolicy(retry_on=(TypeError,))` 失效。
* **修复方案**：
  1. `_close_stream` 按流类型关闭：同步流调用 `close()`，异步流优先 `aclose()` 后回退 `close()`（未声明返回值清理维持两类皆支持）；
  2. `_invoke` 先判断对象是否实现了对应迭代协议（异步查 `__aiter__`，同步查 `__iter__` 或 `__getitem__`），仅协议缺失或返回值非迭代器时判为 `operator_contract`，迭代初始化内部的业务 `TypeError` 保持 `"operator"` 阶段。

---

### R15（P2 / 静态确认缺陷）— `StreamReducer` 同步契约错误在超期后被误改判为 `UnitTimeoutError`

* **位置**：`src/autoagent/core/executor/unit.py`（`execute_segment`、`_reducer_call`）、`src/autoagent/core/executor/hooks.py`（`call_hook`）
* **问题分析**：
  * `call_hook` 拒绝 Reducer 动态返回协程/生成器时抛出 `ContractError`，被 `_reducer_call` 包装为 `phase="stream_reducer"`；
  * 当该调用恰好跨越 `deadline` 时，`execute_segment` 对所有 `exc.phase in ("operator", "stream_reducer")` 一律改判为 `_timed_out()`（`phase="timeout"`, `UnitTimeoutError`），使原本不可重试的 Hook 协议违规触发了 `RetryPolicy(retry_on=(UnitTimeoutError,))`，与 `DESIGN.md` §6.5 约定冲突。
* **修复方案**：在 `hooks.py` 引入内部子类 `_HookContractError(ContractError)`（参照 `_RuntimeAPIError`），在 `execute_segment` 的超时重分类守卫中排除该子类，同时保持用户自行抛出的普通 `ContractError` 行为不变。

---

### R16（P2 / 可选改进与诊断增强）— 节点 Hook 报错缺 `Node ID` 与流式双重 `iter()`/`aiter()`

1. **编译诊断缺失 `Node ID`**（`compiler/compiler.py:_hook`）：`_hook` 直接抛出 `WorkflowCompileError(f"{label}: {exc}", code="HOOK_INVALID")`，绕过了 `compile()` 层的 `f"Node {node.id!r}: ..."` 包装。建议在所有节点级 Hook 调用 `_hook` 时将 `Node {node.id!r}` 拼入 `label`（与 `Edge {edge.id!r} Condition` 对齐）。
2. **自定义 `Iterable`/`AsyncIterable` 每次 Attempt 被调用两次 `__iter__`/`__aiter__`**（`executor/unit.py:_invoke` + `_consume_mapped`）：`_invoke` 获取一次迭代器后，`_consume_mapped`（以及 `for`/`async for`）又调用一次 `iter`/`aiter`。若用户自定义非幂等 `Iterable` 包装器，会重复初始化；且若外层对象与返回迭代器分离，`del result` 后外层无法被关闭。建议 `_consume_mapped` 直接消费 `_invoke` 已获取的 `iterator`，并在 `result is not stream` 时明确关闭策略。

---

## 6. 经核验稳健的关键区域（未发现阻塞问题）

* **图分析与不可变 IR**（`compiler/graph.py`、`compiler/ir.py`）：迭代 Kosaraju 求 SCC、支配树 RPO 与区间构建、同 Header 嵌套旁路检测、兄弟交叉边校验、去背边前向 DAG 环校验、静态无条件控制冲突检测均逻辑闭环，共享 `WorkflowIR` 并发安全。
* **数据所有权与驻存释放**（`runtime/state.py`、`runtime/runtime.py`）：`consumers` 准确排除零参控制边，无消费者输出及时回收；无聚合 `Map` 复制顶层列表后逐槽清理，不污染共享列表或 `InputMapped` 事件；`_suspend` 在末次 Attempt 且无 `stream`/`aggregate` 时即时释放输入。
* **控制与观察机制**（`runtime/runtime.py`、`runtime/result.py`、`executor/unit.py:cancel_tasks`）：`drive.boundary` 多 waiter 的 `asyncio.shield` 保护、`watch()` 的 revision 合并与异 loop pre-drive 隔离、重复原生取消下的子任务清理等待以及 `EventRecorder` 嵌套 `overhead_ns` 剥离均符合设计契约。
* **已记录非阻塞项**：普通函数流返回注解内部含未解析前向引用导致无法识别流式身份，已在 [ROADMAP.md](../ROADMAP.md) Core Simplification 验收中记录为已知非阻塞限制，本报告不重复列为新缺陷。

---

## 7. 建议修复批次与验证要求

建议在启动 Phase 4.4 正式实现前，按以下优先级分批处理（均不改变既有公开架构）：

1. **第一批（必须修复 — P0/P1 正确性与崩溃缺陷）**：`R1`、`R2`、`R7`、`R8`、`R9`、`R11`、`R13`、`R14`。
2. **第二批（语义对齐后修复 — 混合失败与协议边界）**：与项目负责人确认 `R3` 的兄弟族失败语义及 `R12` 的可选关键字参数放宽边界后，连同 `R4`、`R5`、`R15` 一并修复并补齐回归测试。
3. **第三批（按需纳入或随 Phase 4.4 前置清理）**：`R6`（尤其是消除 `SchedulerDelta.resolutions` 重复写入）、`R10`、`R16`。

### 建议验证命令（依据 `AGENTS.md` §5 按变更范围执行）

```bash
# 定向回归（优先运行受影响测试文件）
uv run pytest packages/autoagent-core/tests/test_loops.py \
  packages/autoagent-core/tests/test_events.py \
  packages/autoagent-core/tests/test_user_events.py \
  packages/autoagent-core/tests/test_interaction.py \
  packages/autoagent-core/tests/test_compiler.py \
  packages/autoagent-core/tests/test_stream.py \
  packages/autoagent-core/tests/test_policy.py

# 全量与隔离包验证（第一/二批完成后）
uv run pytest packages/autoagent-core/tests
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests
uv run ruff check packages/autoagent-core
uv run ruff format --check packages/autoagent-core/src packages/autoagent-core/tests
```