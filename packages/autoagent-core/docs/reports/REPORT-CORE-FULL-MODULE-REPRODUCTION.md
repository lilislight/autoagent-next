# AutoAgent Core 全模块审查复现与验证

## 1. 验证基线

- 分支 `core-simplification`，验证时提交 `c7760a3be0ee0616913a4b2064d9708a7e108b04`。生产源码树 `8525090d5a7994060d4585c8ec86a4d31ae374a7` 与 Phase 5 已验收树一致。原审查基线 `e258d21e9dcab59b0a739887627935ba439ac93c` 的生产树为 `cd63a6eae8f82cf5bead0d1ee100e2b08111a280`。比对显示相关 Scheduler、Compiler 签名识别及 Executor 文件内容未变，Runtime 和 RuntimeState 有后续变更。本报告的动态结果均来自当前源码。 [原审查报告](../reviews/CORE-FULL-MODULE-REVIEW.md) · [当前设计](../DESIGN.md) · [设计决策](../DECISIONS.md)
- Python 3.12.16（CPython）、uv 0.13.12、Linux 7.0.0-44-generic x86-64。通过仓库现有 uv 工作区环境运行，禁用 pytest 缓存，将 `RuntimeWarning` 提升为错误。代码与观察脚本仅在临时目录执行。异步同步点使用 Future/Event 或 eager task 的明确准入，控制和挂起路径有 2 秒超时。R10a 和 R15 的 `sleep` 用于制造受控的同步阻塞，测量值为本次实测。
- 三份复现脚本均实际运行并正常结束；输出中的编译错误、业务错误、Scheduler 错误和内部异常是探针结果。Scheduler 在 `PYTHONHASHSEED=1` 和 `17` 下复跑，主要公开结果一致。原 Core 全量 **733 passed**；通过只读 profiler 复跑正式 Loop 套件 **79 passed**。复现命令及完整代码见附录。

## 2. 总览

**确认 9 个 R 编号涉及实现缺陷，共 10 个独立确认项**。确认项为 R1、R2、R3、R8、R9、R10b、R11、R14a、R14b、R15；R14 的关闭和错误分类单列。严重度按实测公开影响重评。

| 编号 | 当前分类 | 实测要点 |
| --- | --- | --- |
| R1 | 已复现，确认缺陷，P1 | 仅交换 Back Edge ID 可使正常失败变为内部 RuntimeError |
| R2 | 已复现，确认缺陷，P1 | 合法混合路由额外产生 `WORKFLOW_STALLED` |
| R3 | 已复现，确认缺陷，P1 | 单入边下游已结算后再次运行；双入边早到变 Stall，晚到对照不 Stall |
| R4 | 已复现，需要负责人确认语义 | 共享 Header 父 Scope 的直接 False 让 Join 仅凭 seed 运行；单循环下 Join 不运行 |
| R5 | 未能复现，尚无法确认 | 证实失败时跨层选边未上交；未证实独立外层 Back 已选仍漏报 |
| R6a | 仅属于可选优化或结构风险 | 同一 Delta 真实存在重复键，所测公开业务与释放正常 |
| R6b | 未能复现，尚无法确认 | DAG 与 Loop 根层失败 Join 的内部表示不同，所测公开行为一致 |
| R6c | 未能复现，尚无法确认 | 合法兄弟切换和正式套件未触发 `revived`，未见重复解析异常 |
| R7 | 已复现，需要负责人确认语义 | 同一个 Suspension 的 User Event 可先 responded 后 suspended；Runtime Event 对照有序 |
| R8 | 已复现，确认缺陷，P1 | 停驻 Resume 交付回调时，已接受 Pause 被推进越过；eager Run 可先取得 drive |
| R9 | 已复现，确认缺陷，P2 | 无 running loop 的同步 respond 抛原生 RuntimeError |
| R10a | 已复现，但属于现有设计行为 | 慢 Chunk Sink 计入执行实耗与 Attempt 预算 |
| R10b | 已复现，确认缺陷，P2 | 捕获自身取消后抛出的 ValueError 被替换为 Stall |
| R10c 扫描 | 仅属于可选优化或结构风险 | 独立 Loop 每次关闭重复扫描等待外部响应的宽 Join 依赖 |
| R10c Cancel | 已复现，但属于现有设计行为 | Sink 内可观察到释放时点差异，控制返回后两条路径均释放 |
| R11 | 已复现，确认缺陷，P1 | partial 包装可调用对象丢失异步或流式身份；普通 Python 嵌套 partial 对照正常 |
| R12 | 已复现，但属于现有设计行为 | 可选 keyword-only 和关键字绑定 partial 被拒；要放宽需负责人确认 |
| R13 | 已复现，需要负责人确认语义 | Reducer、Chunk Mapper/Sink 获得当前 API；挂起始终被拒，错误归属可见 |
| R14a | 已复现，确认缺陷，P2 | 同步流的可用 `close()` 被跳过，有 `aclose(required)` 时正常消费后仍失败 |
| R14b | 已复现，确认缺陷，P1 | 合法 iter/aiter 内业务 TypeError 被视作不重试的协议错误 |
| R15 | 已复现，确认缺陷，P2 | Reducer 动态同步协议违规越过 Deadline 后变成可重试 Timeout |
| R16a | 仅属于可选优化或结构风险 | 节点级 Hook 编译错误缺少 Node ID，错误仍正确拒绝 |
| R16b | 仅属于可选优化或结构风险 | Wrapper 和 Cursor 分离时，各初始化一次。Cursor 正常关闭，弱引用清空 |

## 3. 逐项详情

### R1 — Back Edge 名称影响兄弟 Scope 结算

`scheduler.py` 的 `r1` 使用同一个合法 Shared Header 图。`a` 的入口为 False，`b` 的入口抛 ValueError；外部 Join 另有一条 seed。§5 和 §10 要求根据实际依赖传播失败，标识命名不决定拓扑行为。两种命名应都得到 `failed`、只保留 `h/to-b` 的 Condition 错误。实际 `z-back/a-back` 抛出 `RuntimeError: Occurrence ('join', ()) received a failure after activation.`，公开状态已清到 failed；交换为 `a-back/z-back` 后得到预期结果。两种退出的内部表在清理后均为 0。

当前 `_finalize_boundaries` 对同深度 Scope 按 region ID 反序结算，`_has_open_sibling` 只考虑 active/planned。先关休眠 Scope 时，Join 已被 Skip 依赖标记为待执行，失败 Scope 才送达同一依赖。建议在 Scheduler 结算时区分还在等待关闭的失败兄弟，验证取消及失败传播不受 ID 改名影响。既有契约足以确定修复目标。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L540) · [DESIGN §5、§10](../DESIGN.md)

### R2 — 活跃失败 Scope 误当跨兄弟切换已准入

`scheduler.py` 的 `r2` 首轮走 A 并回 Header；第 2 轮 A 的 Condition 失败、B 的切换条件为 True。编译正常。预期保留 `h/to-a` 的 Condition 错误，失败 Scope 的待选切换按其实际状态终止。实际结果另有 `WORKFLOW_STALLED`，未执行 `join-b`。清理前尚有 `to-a` 的未选中边界及选中的 `seed` Resolution；终态清理后二表均为空。

`resolve_outgoing` 预计算 `entered_scopes` 时已包含 B，但真正的切换边仍寄存在失败的 A 边界，未使 B 活跃。`_finalize_failed_scope` 使用预计算误判 B 可独立继续。建议将失败结算的独立性判定关联到真实准入，保留合法切兄弟和同时成功的独立路径。涉及 Loop Scheduler，现有失败 Scope 契约足够。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L176) · [Phase 4.1 混合出边](../requirements/PHASE4.1.md)

### R3 — 失败的下游依赖重新解析

`scheduler.py` 的 `r3` 覆盖 7 个组合。首轮 `to-a` 选中、兄弟 `to-b` 失败，后者向下游循环 Header `next` 传播失败。后续组合实测如下。

| 下游入口和后续路径 | 实际事实 |
| --- | --- |
| 单入边，A 出口直接退出或经下一轮 Header 退出 | `healthy=1`，只有原 Condition 错误；最终 Delta 的 `into-next` 有同键双写，未执行 B 或 next |
| 单入边，第二轮切向 B | handlers 为 `[('b', 1), ('next', 1)]`；观察到 `next-back` 第一轮先失败关闭、后又执行清理。结果未发布该下游出口 |
| 双入边，A 直接退出或经 Header 退出 | `healthy=1`，只有原 Condition 错误；静止检查前仍有 `into-next` 的未选中 Resolution，最终释放 |
| 双入边，切向 B，seed 已到 | B 执行、next 未执行，额外 `WORKFLOW_STALLED`；静止检查前 `into-next` 选中 Resolution 尚未消费 |
| 双入边，切向 B，seed 由 B 放行 | B 和 seed 执行、next 未执行，只有原 Condition 错误 |

同一已失败下游依赖不应无新独立准入即恢复执行，也不应因到达顺序制造 Stall。当前非根失败 Header 的等待集合消费完便移除，失败 Scope 的实体也在关闭后删除；`_is_failed` 仅保留非 scoped 根节点失败标记或当前实体，晚来的 sibling 结算可再次解析同一 scoped 入口。建议修复下游失败依赖结算的必要生命周期，保留不同真实 Scope 的合法执行。R3 的下游误执行和 Stall 已确认。若拟规定同族后续成功选边在什么情况下可重新进入兄弟，或改变失败依赖的首次发布时间，需负责人另行确认。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L389) · [state.py](../../src/autoagent/core/runtime/state.py#L299) · [DESIGN §5、§10](../DESIGN.md)

### R4 — 父 Scope 的直接 False 是否已独立完成

`scheduler.py` 的 `r4` 比较单循环与共享 Header，两组各测试直接出口的 True/False。共享 Header 情形下，False 时 Join 收到 `('seed',)` 并输出 4，True 时收到 `('seed', 'direct')` 并输出 8，均只有 A 入口的 Condition 错误。单循环的这两个对照 Join 都未运行。源码确实把父 Scope 直接解析的出边都记入 `direct_source_edges`，随后失败结算豁免这些边。

Phase 4.1 要求区分实际失败依赖和正常 False。这里共享 Header 运行在父 Scope，单循环 Header 运行在活跃循环 Scope。是否将父 Scope 已确认的 False 视为独立结果，还是由失败兄弟覆写为失败，现有文档没有为此组合建立判据。建议先确认这条直接依赖的作用域归属及 True/False 对照，当前无直接修改建议。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L176) · [失败范围契约](../requirements/PHASE4.1.md)

### R5 — 跨层选边丢失已观察，外层漏报的先决条件未成立

`scheduler.py` 的 `r5` 和 `r5_inner_back` 验证三组。

- 去掉内层与外层 Back 路径的结构连接后，外层图不再包含内层那条路径。Compiler 拒绝 `outer` 的无条件继续和退出混合，报 `LOOP_STATIC_CONTROL_CONFLICT`。此图不参与缺陷判定。
- 合法连接中，无失败对照先将 `cross-out` 从 inner 结算到 outer，最终报 `LOOP_BACK_EXIT_CONFLICT`。Condition 失败版本记录了 inner 中被选中的 `cross-out`；失败结算没有将其作为选中上交，但外层 latch 也因失败依赖未运行，未观察到原报告所需的独立外层 Back 已选。
- 把 Outer Back 放在内层并行分支，源码观测确认它被选中且先归 inner 边界。同样的跨层冲突在有无附加 Condition 失败时都报内层 `LOOP_CONTROL_CONFLICT`，没有在本对照中漏报。

`_finalize_failed_scope` 在本层使用已确认选择，向父层主要传失败 Resolution。这个实现事实成立，尚不足以证明某个合法可达的外层组合有两个已选事实却未报冲突。暂列未确认，不把潜在记录缺失当成必须修复项；若后续得到符合原先决条件的图，再判断跨层选择证据是否必须保留。本项目前不需要更改设计。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L601) · [已有嵌套冲突测试](../../tests/test_loops.py#L1215)

### R6 — 结算结构观察

- **R6a**。在 `revival(False)` 的有效兄弟退出图中，同一 Delta 的 `middle-out`、`last-out` 各两次；在三次兄弟切换中，`first-out`、`middle-out` 各两次。两个图分别正常得到 `join=1`、`join=3`。Profiler 对正式 Loop 套件观察到 10,989 个 Delta、4 次同键额外写入。遍历真实边界和补结算休眠兄弟出口可能解析同一键；在此前已消费的形态下仍可再入 Delta。没有观察到独立公开失败或资源残留。减少冗余须保护真实依赖与顺序，属可选优化。原报告顾虑的增量 State Operation 不属于当前已验收 Checkpoint。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L712) · [Checkpoint 设计](../DESIGN.md#124-serializationcheckpoint-与-loadunloadphase-44-已确认设计)
- **R6b**。`r6_quiescence` 在根 Scope 制造一条已失败的 Join 入边，另一入边来自合法挂起的 peer。纯 DAG 保存 `dag_failed_inputs={'join': 1}`，带可裁剪 Loop 的图保存 `failed_loop_roots=['join']`。两者在外部响应前都为 suspended，响应后都为 failed，仅有同一真实 Condition 错误，Join 未执行。另一路单独不可达的失败 Join 无诊断对称性风险未被该合法图证实。建议保留例子，当前不要求引入同构计数。 [quiescence.py](../../src/autoagent/core/scheduler/quiescence.py#L17) · [loop.py](../../src/autoagent/core/scheduler/loop.py#L465)
- **R6c**。三兄弟依次切换成功，无 `resolved twice`。正式 79 项 Loop 用例的 10,989 个 Delta 中也未出现 `revived` plan。代码仍有允许 skipped→selected 的分支，以及拒绝冲突 Resolution 的守卫；这不是不可达性证明。暂无公开复现，不建议仅凭覆盖情况删除支持或允许覆盖已保存的依赖。 [loop.py](../../src/autoagent/core/scheduler/loop.py#L389)

### R7 — 重入时 User Event 与同一 Suspension 的因果顺序

`runtime.py` 的 `r7` 使用同一挂起 ID，三组都完成 `work=5`。Runtime Sink 在 `OperatorCallSuspended` 内响应时，Runtime 序号 5→6 仍是 Suspended→Responded，User 序号 1→2 却是 `responded, suspended`。由 User Sink 在收到 `suspended` 后响应，两类 Event 都按对应因果顺序。只启用 User Event 并在 suspended Mapper 内响应，User 序列同样倒置。

挂起事实先登记；`_run_slot` 的 Runtime 交付先于悬挂 User Mapper，且后者要等 Mapper 返回后才分配序号。内层 respond 原子提交且即时发事件，因此能抢先。当前 User Sink 重入对照也未有旧报告假设的 trace 初始化异常。契约说明真实触发边界、生成时分配序号、同步即时交付及合法重入，明确两类序号独立；尚需确认同一 User 流同一 ID 的因果交付是否必须强制，以及如何与既有即时、可重入契约一起实现。建议先作此决定；Runtime 业务结果无错。 [runtime.py](../../src/autoagent/core/runtime/runtime.py#L1073) · [User Recorder](../../src/autoagent/core/_user_event_recording.py#L53) · [Phase 4.3 §2、§4](../requirements/PHASE4.3.md)

### R8 — 停驻 Resume 的重入准入窗口

`runtime.py` 的 `r8` 在同步 `SuspensionResponded` 回调中用 `asyncio.eager_task_factory` 立即运行另一项控制。suspended 上的回调 Pause 同步返回 paused，外层 Resume 随后发 `InvocationResumed`，消费续体并返回第二个 suspension（请求 8）。因果序列中 `InvocationPaused` 在 `InvocationResumed` 之前。已处于 paused 的 Pause 对照按状态矩阵拒绝。suspended 和 paused 上的回调 Run 均可先把状态变为 running、取得 drive；两次对照均只执行一次续体、只发一条 Resumed，原报告提出的重复 Resumed 未复现。

§8、§9 和 Phase 3.1 已要求 Resume 原子接受与启动唯一 drive，按实际准入顺序与 Pause 结算。`resume` 在响应接受及回调返回后才检查 `_active` 或启动 `_drive`；回调里看到的仍是旧停驻状态。建议 Runtime 在响应批次正式接受后、外部交付前确定唯一 drive 的准入事实，并验证响应拒绝、回调失败及同源 Event 顺序。无需更改已有控制矩阵，涉及回调发布位置的具体取舍可在修复审查中核对。 [runtime.py](../../src/autoagent/core/runtime/runtime.py#L385) · [当前控制契约](../DESIGN.md#8-invocation-生命周期与-control)

### R9 — 无 running loop 的同步控制异常

`runtime.py` 的 `r9` 在 `asyncio.run` 结束后，从普通同步代码对 suspended 或 paused 的 Invocation 调用 respond。确切结果为原生 `RuntimeError: no running event loop`，`isinstance(exc, InvocationControlError)` 为 False，挂起仍有 1 项。created 上先由生命周期准入拒绝并抛 `InvocationControlError`；从另一个正在运行的 loop 调用 suspended/paused 上的 respond 也正确抛同一 Core 异常。§8.2 和 §9 对这类拒绝有统一异常契约。`_admit` 在 `_check_owner` 前直接取 running loop。建议将这个可预期失配转换成控制异常，保留挂起和独立 loop 限制。无需设计决策。 [runtime.py](../../src/autoagent/core/runtime/runtime.py#L517) · [DESIGN §8、§9](../DESIGN.md)

### R10 — 时限、自己取消和清理

- **R10a**。`runtime.py` 的 `r10a` 用同一个单 Chunk 流、同步 Sink 和三组预算。一次报告重跑中，25 ms 预算下空载 Sink 完成，Call `execution_ns` 为 `43_214`。Sink 人为阻塞约 60 ms 后，250 ms 预算完成，Call `execution_ns` 为 `60_282_007`，Sink 占 `60_157_871` ns。25 ms 预算得到 `UnitTimeoutError`，Call `execution_ns` 为 `60_443_181`，Sink 占 `60_315_723` ns。源码 `_reduce.add` 在 Attempt 计时区域内同步执行 Chunk 映射和交付。Phase 4.3 明确慢交付可阻塞真实执行且沿用时钟和预算，Phase 4.2 的 Segment 时间包括 Stream 实际消费。不建议按缺陷改动。若要引入独立预算，需另作设计决定。 [unit.py](../../src/autoagent/core/executor/unit.py#L244) · [Phase 4.3 §4](../requirements/PHASE4.3.md)
- **R10b**。`r10b` 的 Operator 通过 `task.cancel()` 和一次 `await asyncio.sleep(0)` 确定性注入自己的取消，捕获后抛 `ValueError("business after self-cancel")`。计数为 1 时出现 `OperatorCallCancelled`、`SchedulerFailed`，终态唯一错误为 `WORKFLOW_STALLED`；捕获后先 `uncancel()` 的对照计数为 0，正确记录 `OperatorCallFailed` 和 operator 阶段的 ValueError。Core 没收到 Invocation 取消，`task.cancelling()` 只是未清除的请求计数。`_run_slot` 仅凭该计数在 `ExecutionFailure` 路径提前返回，未结算 Unit。建议区分由 Core 放弃的任务和 Operator 已捕获取消后报告的真实异常；验证保留 native cancellation、Timeout 和 Map peer cancel。无须为普通业务异常重分类建立新策略。 [runtime.py](../../src/autoagent/core/runtime/runtime.py#L975) · [DESIGN §10](../DESIGN.md)
- **R10c 扫描**。`r10c_scan` 让一个外部挂起延迟宽 Join，独立 Loop 正常推进。32 次关闭时，0/128/512 条等待 Resolution 分别在关闭入口留存 0/4,096/16,384 条次；128 次关闭、宽度 128 也为 16,384 条次。这些独立入边直到外部回复才消费，因此是实际被全表扫描的独立依赖数，不是每次闭合总扫描量或执行时间。四组回复后均正确完成。若真实工作负载需要，可先量化热点并评估按 Scope 精确处理；当前属性能优化。 [state.py](../../src/autoagent/core/runtime/state.py#L376)
- **R10c Cancel**。`r10c_cancel` 从 created、suspended、paused、running 分别显式取消。前三组同步 `InvocationCancelled` Sink 内的 Context 值弱引用仍活着，running 组已经失效。四组控制返回后弱引用全部失效，结果都是 cancelled、无额外错误或输出。活跃路径在 `_cleanup` 清 Context，非活跃路径随局部 RuntimeState 释放。契约保证终态和所需资源清理，未规定弱引用必须在 Sink 回调前失效。不建议为对称性修复。 [runtime.py](../../src/autoagent/core/runtime/runtime.py#L366) · [DESIGN §8.3](../DESIGN.md#83-pause-与-cancel)

### R11 — partial 可调用对象的静态识别

`executor.py` 的 `r11` 中，直接 async 对象成功得到 `work=4`，绑定一个位置参数的 async 对象 partial 被编译为 `is_async=False`，执行报“undeclared awaitable or stream”。直接 generator 对象识别为 sync stream，包有 partial 时配置 Stream 的版本编译拒绝，不配置 Stream 的版本执行报 operator_contract；async-generator 对象 partial 同样无法正确声明 Stream。直接 async Hook 在编译期拒绝，partial 包装的同一 Hook 通过编译后才因返回 awaitable 失败。另用分离的注解全局表复现直接对象解析到 `list`、partial 留下原 `'Alias'` 字符串。普通 Python 函数的双层位置绑定 partial 成功得到 6；当前 CPython 折叠普通嵌套 partial，该子说法没有复现。

`inspect_callable` 从 partial 取 `.func` 后停止于对象本身，Callable 的 `__call__` 身份及函数全局表未用于检查。建议在保持绑定后调用签名的同时识别最终执行目标，测试 async、generator、Hook 禁止项及注解回退。现有同步/异步调用协议足以确定正误。 [contract.py](../../src/autoagent/core/contract.py#L41) · [compiler.py](../../src/autoagent/core/compiler/compiler.py#L372)

### R12 — 可选关键字参数的签名范围

`executor.py` 的 `r12` 运行可选和必需 keyword-only、关键字绑定 partial、位置绑定 partial 及 Hook 对照。前三者均 `NODE_CONTRACT_INVALID`，位置绑定和带可选 keyword-only 的同步 Hook 分别输出 9、6。现有 `_handler` 只认位置参数种类，Hook 用 `signature.bind` 判断可调用性，两者契约不同。普通 Python 能调用这些写法，并不等同于现已批准的 Operator 声明方式包含它们。当前不是实现缺陷。若要放宽，应由负责人明确 Entry 和 Continuation 的可选关键字参数规则，以及仍不接受的必填关键字和可变参数。 [compiler.py](../../src/autoagent/core/compiler/compiler.py#L251)

### R13 — 流消费期间 RuntimeAPI 的可见边界

`executor.py` 的 `r13` 记录 generator、Reducer initial/add/finish、Chunk Mapper/Sink 均获得同一 Segment 的 API；OutputBinding 明确拒绝访问。Reducer 调用 suspend 时失败为 `_RuntimeAPIError / suspension_contract`，无挂起；Chunk Mapper 和 Sink 分别尝试时由 User Event 的 mapper/sink 失败日志隔离，业务仍输出 3。代码把 `access.streaming` 保持到整个 `_invoke` 结束，`_handler_failure` 统一标记框架 RuntimeAPI 违规。

§6.2、§6.4 明确流及 Hook 不可 Suspend，§9 和 Phase 3.1 按当前 Segment/Task 限定能力，无单独说明同一 Task 的流式回调是否能读取 API，以及该拒绝是否应带 Reducer 来源。当前未出现成功挂起或状态修改。若希望缩窄访问期或同时区分 Hook 来源，需负责人确认，不能把原审查的隔离建议当成既定契约。 [unit.py](../../src/autoagent/core/executor/unit.py#L183) · [suspension.py](../../src/autoagent/core/suspension.py#L56) · [Phase 3.1 §4](../requirements/PHASE3.1.md)

### R14 — 关闭协议与迭代异常归属

- **R14a**。`executor.py` 的 `r14_close` 使用合法同步/异步双协议 Cursor。同步与异步消费分别走 iter/aiter，结束均只调用 aclose。有可正常使用的同步 close，但同时存在需参数的 aclose 时，该同步流已经正常耗尽却失败为 operator 阶段的 TypeError，close 未调用。当前 `_close_stream` 不接收已选消费类型，优先取同名 aclose。建议使关闭走与已声明流一致的资源协议，保留真实失败和取消时的清理；异步回退等没有明确的细节可在 Review 中核对。同步流程因无关异步方法而失败已确认。 [unit.py](../../src/autoagent/core/executor/unit.py#L329)
- **R14b**。`r14_iter` 使用有效自定义 Iterator/AsyncIterator，初始化首次抛业务 TypeError，配置重试 TypeError。两种都只尝试一次并变为 `ContractError / operator_contract`。同一步抛 ValueError 的控制均重试并输出 3；显式返回 list 作为迭代器的无效协议控制均仍正确拒绝。当前所有 iter/aiter 初始化 TypeError 由同一个捕获分支归类。建议在可确定的真实协议失败与业务方法已执行后抛错之间保留区别；不要把所有 TypeError 统一设为可重试，也不要仅凭静态条件否定合法迭代。既有错误与 Retry 契约足以确认目标。 [unit.py](../../src/autoagent/core/executor/unit.py#L189) · [DESIGN §6.5、§10](../DESIGN.md)

### R15 — Reducer 动态协议错误越过 Deadline

`executor.py` 的 `r15` 让同步声明的 Reducer 动态返回协程，`call_hook` 实际关闭协程。15 ms 预算内，错误为 `ContractError / stream_reducer`，1 次尝试、`will_retry=False`。同步阻塞约 45 ms 后返回相同违规对象时，终态成 `UnitTimeoutError / timeout`，2 次尝试，`will_retry=[True, False]`。越期后抛普通 ValueError 的业务对照也如设计走 Timeout 和 Retry。

`execute_segment` 重分类时只看 `stream_reducer` 阶段和真实时钟，`call_hook` 已确认的动态协议错误未和普通用户异常区分。§6.5 明确已确定的契约错误维持原分类。建议给这个已确定的框架协议错误保留足够的内部辨识，普通业务异常仍按现有 Deadline 处理，仅涉及 Executor/Hook 错误流。无须将用户自己抛的同名异常一律改成不重试。 [unit.py](../../src/autoagent/core/executor/unit.py#L130) · [hooks.py](../../src/autoagent/core/executor/hooks.py#L10)

### R16 — 诊断和迭代初始化次数

- **R16a**。`executor.py` 的诊断组用 async InputMapping、OutputBinding、Condition。三者均 `HOOK_INVALID`；前两条只含 Hook 名，无 `work` Node ID，Condition 包含 `named-edge`。Compiler 的 `_hook` 直接抛 `WorkflowCompileError`，普通节点合同的包裹捕获的是 `ContractError`。属诊断增强，现有协议拒绝正确，无需改变签名集合。 [compiler.py](../../src/autoagent/core/compiler/compiler.py#L251)
- **R16b**。`r16` 比较同步/异步、配或不配 Chunk Mapper，以及第一次 Cursor pull 失败后 Retry。分离对象的实际序列每 Attempt 均为 Wrapper iter/aiter 一次、Cursor iter/aiter 一次、Cursor close 一次。正常与 Retry 后都输出 3，全部 Wrapper 弱引用清空，未调用 Wrapper.close。自迭代对象（R14 组对照）才在同一对象上调用两次 iter/aiter。源码 `_invoke` 获取 Cursor，后续 `_consume_mapped` 或循环再获取其迭代协议。有可减少的二次协议调用，但未证实实际重复构建 Wrapper、遗留对象或违反获得的 Cursor 的关闭契约。若主张还应主动关闭分离的 Wrapper，需先确认其所有权与双方共用资源时的关闭规则。 [unit.py](../../src/autoagent/core/executor/unit.py#L189)

## 4. 交接建议

- **按现有契约修复**：R1、R2、R3 的下游失效依赖、R8、R9、R10b、R11、R14a/b、R15。优先覆盖 R1–R3 与 R8 的公开错误、进度及顺序，保留真实合法拓扑和控制行为。
- **确认语义后再选方案**：R4 的父 Scope 直接 False，R7 同一 User 对象的因果交付，R13 流式辅助回调的 API 可见期，R3 若要改变整个兄弟族的进入或失败发布时间，以及 R12 若要放宽接受的签名。
- **当前无需处理**：R10a 和 R10c Cancel 符合现有行为。R5 原组合及 R6b/c 保留验证证据，暂没有独立公开失败支撑改动；尤其不据此删 `revived` 或把未复现写成不存在。
- **可延期优化**：R6a 的重复 Delta 工作、R10c 的 Scope 扫描、R16a 的编译诊断与 R16b 的额外迭代协议调用。若继续调查 Wrapper 关闭，先确认资源所有权。

## 5. 可执行附录

在仓库根执行。三个 Python 块包含实际运行的脚本，`--pytest` 模式仅观察正式套件生成的 Delta。提取命令将脚本写入临时目录。

```sh
phase_repro_dir=$(mktemp -d /tmp/autoagent-core-repro.XXXXXX)
uv run --offline --locked --no-sync python - "$phase_repro_dir" <<'PY'
import re
import sys
from pathlib import Path

report = Path("packages/autoagent-core/docs/reports/REPORT-CORE-FULL-MODULE-REPRODUCTION.md")
target = Path(sys.argv[1])
blocks = re.findall(
    r"^```python (scheduler|runtime|executor)\.py\n(.*?)^```$",
    report.read_text(encoding="utf-8"),
    re.MULTILINE | re.DOTALL,
)
assert sorted(name for name, _ in blocks) == ["executor", "runtime", "scheduler"]
for name, source in blocks:
    (target / f"{name}.py").write_text(source, encoding="utf-8")
PY
uv run --offline --locked --no-sync env PYTHONHASHSEED=1 python -W error::RuntimeWarning "$phase_repro_dir/scheduler.py"
uv run --offline --locked --no-sync env PYTHONHASHSEED=17 python -W error::RuntimeWarning "$phase_repro_dir/scheduler.py"
uv run --offline --locked --no-sync python -W error::RuntimeWarning "$phase_repro_dir/runtime.py"
uv run --offline --locked --no-sync python -W error::RuntimeWarning "$phase_repro_dir/executor.py"
uv run --offline --locked --no-sync python "$phase_repro_dir/scheduler.py" --pytest
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
```

<details>
<summary>Scheduler R1–R6 · scheduler.py</summary>

```python scheduler.py
import asyncio
import sys
from collections import Counter
from contextlib import contextmanager

from autoagent.core import Edge, Invocation, Node, Operator, Workflow, WorkflowCompiler
from autoagent.core.runtime.state import RuntimeState
from autoagent.core.scheduler.quiescence import check_quiescence


def identity(value):
    return value


def advance(value):
    return value + 1


def yes(_):
    return True


def no(_):
    return False


def broken(_):
    raise ValueError("condition probe")


def join(ctx):
    return sum(ctx.incoming.values())


def node(name, handler=identity, **options):
    return Node(name, Operator(name, handler), **options)


def workflow(name, nodes, edges, policy="continue_running_branch"):
    return Workflow(name, tuple(nodes), tuple(edges), failure_policy=policy)


def summary(result):
    return (
        result.state.status,
        dict(result.outputs),
        tuple(
            (
                error.type,
                error.phase,
                error.node_id,
                error.edge_id,
                error.code,
                error.message,
            )
            for error in result.errors
        ),
    )


@contextmanager
def deltas(callback, quiescence=None):
    # Observe deltas produced by valid public executions without replacing Core.
    code = RuntimeState.apply.__code__

    def profile(frame, event, arg):
        if event == "call" and frame.f_code is code:
            callback(frame.f_locals["self"], frame.f_locals["delta"])
        if event == "call" and quiescence and frame.f_code is check_quiescence.__code__:
            quiescence(frame.f_locals["state"])

    previous = sys.getprofile()
    sys.setprofile(profile)
    try:
        yield
    finally:
        sys.setprofile(previous)


async def run(label, graph, value=0):
    try:
        ir = WorkflowCompiler().compile(graph)
    except Exception as exc:
        print(
            label, "compile", type(exc).__name__, getattr(exc, "code", None), str(exc)
        )
        return
    invocation = Invocation(ir, input=value)
    state = invocation._state
    held = []
    before_cleanup = []
    selected_bounds = []

    def inspect_quiescence(s):
        before_cleanup.append(
            (
                [(item.edge_id, item.selected) for item in s.boundaries.values()],
                [
                    (item.edge_id, item.selected, item.failed)
                    for item in s.resolutions.values()
                ],
                sorted(
                    (key[0], sorted(edges))
                    for key, edges in s.loop_failed_entries.items()
                ),
            )
        )

    def observe(s, d):
        selected_bounds.extend(
            (row.edge_id, tuple(frame.loop_region_id for frame in row.loop_scope))
            for row in d.boundary_resolutions
            if row.selected and row.edge_id in ("outer-back", "cross-out")
        )
        if d.closed_boundaries or d.revived:
            retained = [str(item.id) for item in s.boundaries.values()]
            dup = [
                (edge, count)
                for edge, count in Counter(
                    (item.edge_id, item.target_scope) for item in d.resolutions
                ).items()
                if count > 1
            ]
            selected = [
                (row.edge_id, row.selected)
                for row in d.boundary_resolutions
                if row.edge_id in ("outer-back", "cross-out")
            ]
            held.append(
                (tuple(d.closed_boundaries), len(d.revived), dup, retained, selected)
            )

    try:
        with deltas(observe, inspect_quiescence):
            result = await asyncio.wait_for(invocation.run(), 2)
        print(label, summary(result))
    except Exception as exc:
        print(
            label,
            type(exc).__name__,
            str(exc),
            "public status",
            invocation.result.state.status,
        )
    print(
        label,
        "settlement observations",
        held,
        "selected boundaries",
        selected_bounds,
        "pre-cleanup",
        before_cleanup,
        "post-cleanup",
        len(state.boundaries),
        len(state.resolutions),
    )


def r1(a, b):
    return workflow(
        "r1",
        [
            node("start"),
            node("h"),
            node("a"),
            node("b"),
            node("join", input_mapping=join),
            node("end-b"),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join"),
            Edge("to-a", "h", "a", no),
            Edge("to-b", "h", "b", broken),
            Edge(a, "a", "h", yes),
            Edge(b, "b", "h", yes),
            Edge("a-out", "a", "join", no),
            Edge("b-out", "b", "end-b", no),
        ],
    )


def r2():
    def to_a(ctx):
        if ctx.output == 1:
            return broken(ctx)
        return True

    return workflow(
        "r2",
        [
            node("start"),
            node("h"),
            node("a", advance),
            node("b"),
            node("end-a"),
            node("join-b", input_mapping=join),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join-b"),
            Edge("to-a", "h", "a", to_a),
            Edge("to-b", "h", "b", lambda ctx: ctx.output == 1),
            Edge("b1", "a", "h", yes),
            Edge("b2", "b", "h", no),
            Edge("a-out", "a", "end-a", no),
            Edge("b-out", "b", "join-b", yes),
        ],
    )


def r3(extra, switch, called, header_exit=False, late_seed=False):
    seed_gate = asyncio.Event()

    def to_b(ctx):
        if ctx.output == 0:
            return broken(ctx)
        return switch

    def first_out(ctx):
        return not switch

    def observed(name):
        def handler(value):
            called.append((name, value))
            if name == "b":
                seed_gate.set()
            return value

        return handler

    async def seed(value):
        await seed_gate.wait()
        called.append(("seed", value))
        return value

    def local_header(ctx):
        return join(ctx)

    nodes = [
        node("start"),
        node("h"),
        node("a", advance),
        node("b", observed("b")),
        node("healthy"),
        node("next", observed("next"), input_mapping=local_header),
        node("latch"),
        node("end"),
    ]
    edges = [
        Edge("enter", "start", "h"),
        Edge("to-a", "h", "a", lambda ctx: ctx.output == 0),
        Edge("to-b", "h", "b", to_b),
        Edge("b1", "a", "h", yes if (switch or header_exit) else no),
        Edge("b2", "b", "h", no),
        Edge("into-next", "b", "next", yes),
        Edge(
            "healthy",
            "h" if header_exit else "a",
            "healthy",
            (lambda ctx: ctx.output == 1) if header_exit else first_out,
        ),
        Edge("next-work", "next", "latch"),
        Edge("next-back", "latch", "next", no),
        Edge("next-out", "latch", "end", yes),
    ]
    if extra and late_seed:
        nodes.append(node("seed", seed))
        edges.extend(
            (Edge("start-seed", "start", "seed"), Edge("seed", "seed", "next"))
        )
    elif extra:
        edges.append(Edge("seed", "start", "next"))
    return workflow("r3", nodes, edges)


def r4(siblings, direct, inputs):
    def joined(ctx):
        inputs.append(tuple(ctx.incoming))
        return join(ctx)

    return workflow(
        "r4",
        [
            node("start"),
            node("h"),
            node("a"),
            node("end-a"),
            node("join", input_mapping=joined),
            *([node("b"), node("end-b")] if siblings else []),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join"),
            Edge("fail-a", "h", "a", broken),
            Edge("a-back", "a", "h", yes),
            Edge("a-exit", "a", "end-a", no),
            Edge("direct", "h", "join", yes if direct else no),
            *(
                [
                    Edge("to-b", "h", "b", no),
                    Edge("b-back", "b", "h", yes),
                    Edge("b-exit", "b", "end-b", no),
                ]
                if siblings
                else []
            ),
        ],
    )


def r5(raise_condition, connected):
    # The latch has a direct parent input; use an actual Join when an inner
    # edge also feeds it, rather than inventing an independent outer Back.
    return workflow(
        "r5",
        [
            node("start"),
            node("outer"),
            node("inner"),
            node("left"),
            node("right"),
            node("inner-latch", input_mapping=join),
            node("outer-latch", input_mapping=join),
            node("end"),
            node("bad"),
        ],
        [
            Edge("enter", "start", "outer"),
            Edge("to-inner", "outer", "inner"),
            Edge("to-outer-latch", "outer", "outer-latch"),
            Edge("left", "inner", "left"),
            Edge("right", "inner", "right"),
            Edge("join-left", "left", "inner-latch", no),
            Edge("join-right", "right", "inner-latch", no),
            Edge("inner-back", "inner-latch", "inner", yes),
            Edge("outer-back", "outer-latch", "outer", yes),
            Edge("cross-out", "left", "end", yes),
            Edge("bad-out", "right", "bad", broken if raise_condition else no),
            *(
                [Edge("feeds-outer", "inner-latch", "outer-latch", no)]
                if connected
                else []
            ),
        ],
    )


def r5_inner_back(fails):
    # Outer Back is selected inside the Inner Scope, so both selected facts
    # first arrive at that boundary. This is a different, legal control case.
    return workflow(
        "r5-inner-back",
        [
            node("start"),
            node("outer"),
            node("inner"),
            node("left"),
            node("right"),
            node("inner-latch", input_mapping=join),
            node("end"),
            node("bad"),
        ],
        [
            Edge("enter", "start", "outer"),
            Edge("to-inner", "outer", "inner"),
            Edge("left", "inner", "left"),
            Edge("right", "inner", "right"),
            Edge("join-left", "left", "inner-latch", no),
            Edge("join-right", "right", "inner-latch", no),
            Edge("inner-back", "inner-latch", "inner", yes),
            Edge("outer-back", "left", "outer", yes),
            Edge("cross-out", "right", "end", yes),
            Edge("bad-out", "right", "bad", broken if fails else no),
        ],
    )


def pytest_probe():
    import pytest

    counts = Counter()
    examples = []

    def observe(state, delta):
        counts["deltas"] += 1
        unique = len({item.id for item in delta.resolutions})
        counts["same-key resolution writes"] += len(delta.resolutions) - unique
        counts["revived plans"] += len(delta.revived)
        if delta.revived and len(examples) < 3:
            examples.append([plan.id for plan in delta.revived])

    with deltas(observe):
        code = pytest.main(
            [
                "-q",
                "-p",
                "no:cacheprovider",
                "-W",
                "error::RuntimeWarning",
                "packages/autoagent-core/tests/test_loops.py",
            ]
        )
    print("R6 formal suite profiling", counts, examples)
    return code


def revival(switches):
    count = 3
    bodies = [f"b{i}" for i in range(count)]
    edges = [
        Edge("enter", "start", "h"),
        Edge("seed", "start", "join"),
        *(
            Edge(
                "pick-" + name,
                "h",
                name,
                lambda ctx, i=i: ctx.output == i if switches else i == 0,
            )
            for i, name in enumerate(bodies)
        ),
        *(
            Edge("back-" + name, name, "h", yes if switches and i < 2 else no)
            for i, name in enumerate(bodies)
        ),
        Edge("first-out", bodies[0], "join", no if switches else yes),
        Edge("last-out", bodies[-1], "join", yes),
        Edge("middle-out", bodies[1], "join", no),
    ]
    return workflow(
        "r6-revived",
        [
            node("start"),
            node("h"),
            *(node(name, advance) for name in bodies),
            node("join", input_mapping=join),
        ],
        edges,
    )


async def r6_quiescence(loops):
    from autoagent.core import RuntimeAPI

    def park(value):
        return RuntimeAPI.current().suspend(request="peer", output=value)

    peer = Node(
        "peer", Operator("peer", park, continuations={"done": lambda x, y: x + y})
    )
    graph = workflow(
        "r6-quiescence",
        [
            node("start"),
            node("race"),
            peer,
            node("join", input_mapping=join),
            *([node("l"), node("exit")] if loops else []),
        ],
        [
            Edge("a", "start", "race"),
            Edge("b", "start", "peer"),
            Edge("bad", "race", "join", broken),
            Edge("other", "peer", "join"),
            *(
                [
                    Edge("dormant", "start", "l", no),
                    Edge("back", "l", "l", no),
                    Edge("out", "l", "exit", yes),
                ]
                if loops
                else []
            ),
        ],
    )
    inv = Invocation(graph, input=2)
    async with asyncio.timeout(2):
        first = await inv.run()
        state = inv._state
        print(
            "R6 quiescence",
            loops,
            summary(first),
            dict(state.dag_failed_inputs),
            sorted(state.failed_loop_roots),
            len(first.state.suspensions),
        )
        if first.state.suspensions:
            [sid] = first.state.suspensions
            print("R6 resume", loops, summary(await inv.resume({sid: 3})))


async def main():
    await run("R1 z/a", r1("z-back", "a-back"))
    await run("R1 a/z", r1("a-back", "z-back"))
    await run("R2", r2())
    for extra, switch, header, late in (
        (False, False, False, False),
        (False, False, True, False),
        (False, True, False, False),
        (True, False, False, False),
        (True, False, True, False),
        (True, True, False, False),
        (True, True, False, True),
    ):
        called = []
        label = f"R3 extra={extra} switch={switch} header-exit={header} late={late}"
        await run(label, r3(extra, switch, called, header, late))
        print(label, "handlers", called)
    for siblings in (False, True):
        for direct in (False, True):
            inputs = []
            label = f"R4 siblings={siblings} direct={direct}"
            await run(label, r4(siblings, direct, inputs), value=4)
            print(label, "actual join keys", inputs)
    for fail in (False, True):
        for connected in (False, True):
            await run(
                f"R5 condition-failure={fail} connected={connected}",
                r5(fail, connected),
            )
    for fails in (False, True):
        await run(f"R5 back-from-inner={fails}", r5_inner_back(fails))
    for switches in (False, True):
        await run(f"R6 siblings-switch={switches}", revival(switches))
    for loops in (False, True):
        await r6_quiescence(loops)


if __name__ == "__main__":
    if sys.argv[1:] == ["--pytest"]:
        raise SystemExit(pytest_probe())
    asyncio.run(main())
```

</details>

<details>
<summary>Runtime 与 Event R7–R10 · runtime.py</summary>

```python runtime.py
import asyncio
import time
import weakref
from collections import Counter
from collections.abc import Iterator

from autoagent.core import (
    Edge,
    Invocation,
    InvocationControlError,
    Node,
    Operator,
    RuntimeAPI,
    Stream,
    TimeoutPolicy,
    UserEvents,
    UserEventSpec,
    Workflow,
)
from scheduler import deltas, identity, join, summary


class Sink:
    runtime_event_enabled = True
    runtime_level = "standard"
    user_event_enabled = True

    def __init__(self, runtime=None, user=None):
        self.runtime = runtime
        self.user = user
        self.events = []
        self.messages = []

    def append_runtime_event(self, event):
        self.events.append(event)
        if self.runtime:
            self.runtime(event)

    def append_user_event(self, event):
        self.messages.append(event)
        if self.user:
            self.user(event)


def parked(value):
    return RuntimeAPI.current().suspend(request=value, output=value)


def finish(value, response):
    return value + response


def spec(ctx):
    return UserEventSpec(ctx.phase, ctx.value)


def single(handler, continuation=None, **options):
    continuations = {} if continuation is None else {"done": continuation}
    return Workflow(
        "probe",
        (
            Node(
                "work",
                Operator("probe", handler, continuations=continuations),
                **options,
            ),
        ),
        (),
    )


async def r7(source):
    def on_runtime(event):
        if source == "runtime-sink" and event.event_type == "OperatorCallSuspended":
            inv.respond({event.payload["suspension_id"]: 2})

    def on_user(event):
        if source == "user-sink" and event.phase == "suspended":
            inv.respond({event.suspension_id: 2})

    def suspended(ctx):
        if source == "user-mapper":
            inv.respond({ctx.suspension_id: 2})
        return spec(ctx)

    sink = Sink(on_runtime, on_user)
    if source == "user-mapper":
        sink.runtime_event_enabled = False
    inv = Invocation(
        single(
            parked, finish, user_events=UserEvents(suspended=suspended, responded=spec)
        ),
        input=3,
        event_sink=sink,
    )
    result = await asyncio.wait_for(inv.run(), 2)
    ids = {event.suspension_id for event in sink.messages}
    print(
        "R7",
        source,
        summary(result),
        [
            (event.sequence, event.event_type)
            for event in sink.events
            if event.event_type in ("OperatorCallSuspended", "SuspensionResponded")
        ],
        [(event.sequence, event.phase) for event in sink.messages],
        "one suspension",
        len(ids) == 1,
    )


async def r8(action, initially_paused):
    controls = []
    admissions = []
    visited = []

    def continued(value, response):
        visited.append(response)
        return parked(value + response)

    def on_runtime(event):
        if event.event_type != "SuspensionResponded":
            return
        admissions.append(("before", inv.result.state.status))
        controls.append(asyncio.create_task(getattr(inv, action)()))
        admissions.append(("after", inv.result.state.status, controls[-1].done()))

    sink = Sink(on_runtime)
    sink.user_event_enabled = False
    inv = Invocation(single(parked, continued), input=7, event_sink=sink)
    async with asyncio.timeout(2):
        first = await inv.run()
        if initially_paused:
            await inv.pause()
        [sid] = first.state.suspensions
        cursor = len(sink.events)
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            resumed = await inv.resume({sid: 1})
            settled = []
            for task in controls:
                try:
                    settled.append((await task).state.status)
                except InvocationControlError as exc:
                    settled.append((type(exc).__name__, str(exc)))
        finally:
            loop.set_task_factory(previous)
        events = [event.event_type for event in sink.events[cursor:]]
        print(
            "R8",
            action,
            initially_paused,
            admissions,
            settled,
            resumed.state.status,
            visited,
            events,
            "requests",
            [item.request for item in resumed.state.suspensions.values()],
        )


def r9():
    for parked_state in ("created", "suspended", "paused"):
        inv = Invocation(single(parked, finish), input=1)

        async def prepare():
            first = await inv.run()
            if parked_state == "paused":
                await inv.pause()
            return next(iter(first.state.suspensions))

        sid = "none" if parked_state == "created" else asyncio.run(prepare())
        try:
            inv.respond({sid: 2})
        except Exception as exc:
            print(
                "R9",
                parked_state,
                type(exc).__name__,
                str(exc),
                isinstance(exc, InvocationControlError),
                len(inv.result.state.suspensions),
            )

        async def foreign_loop():
            try:
                inv.respond({sid: 2})
            except InvocationControlError as exc:
                print("R9 foreign loop", parked_state, type(exc).__name__, str(exc))

        if parked_state != "created":
            asyncio.run(foreign_loop())


class Sum:
    def initial(self, ctx):
        return 0

    def add(self, ctx, state, chunk):
        return state + chunk

    def finish(self, ctx, state):
        return state


def chunks(value) -> Iterator[int]:
    yield value


async def r10a():
    for delay, budget in ((0, 0.025), (0.060, 0.250), (0.060, 0.025)):
        spends = []

        def on_user(event):
            started = time.monotonic_ns()
            if delay:
                time.sleep(delay)  # Deliberately simulate a blocking Sink.
            spends.append(time.monotonic_ns() - started)

        sink = Sink(user=on_user)
        graph = single(
            chunks,
            stream=Stream(Sum()),
            timeout=TimeoutPolicy(budget),
            user_events=UserEvents(chunk=spec),
        )
        inv = Invocation(graph, input=4, event_sink=sink)
        result = await asyncio.wait_for(inv.run(), 2)
        call = next(
            event
            for event in sink.events
            if event.event_type in ("OperatorCallCompleted", "OperatorCallFailed")
        )
        print(
            "R10a",
            delay,
            budget,
            summary(result),
            "sink_ns",
            spends,
            "execution_ns",
            call.timing.execution_ns,
        )


async def r10b(clear):
    entered = []

    async def failing(value):
        task = asyncio.current_task()
        task.cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            if clear:
                task.uncancel()
            entered.append(task.cancelling())
            raise ValueError("business after self-cancel") from None

    sink = Sink()
    result = await asyncio.wait_for(
        Invocation(single(failing), input=1, event_sink=sink).run(), 2
    )
    print(
        "R10b",
        clear,
        entered,
        summary(result),
        [
            event.event_type
            for event in sink.events
            if event.event_type
            in ("OperatorCallFailed", "OperatorCallCancelled", "SchedulerFailed")
        ],
    )


async def r10c_cancel(mode):
    class Payload:
        pass

    value = Payload()
    ref = weakref.ref(value)
    alive = []
    started = asyncio.Event()

    def on_runtime(event):
        if event.event_type == "InvocationCancelled":
            alive.append(ref() is not None)

    async def wait(value):
        started.set()
        await asyncio.Event().wait()

    sink = Sink(runtime=on_runtime)
    sink.runtime_level = "basic"
    active = mode == "running"
    flow = single(wait) if active else single(parked, finish)
    inv = Invocation(flow, input=0, context={"held": value}, event_sink=sink)
    del value
    async with asyncio.timeout(2):
        driving = None
        if active:
            driving = asyncio.create_task(inv.run())
            await started.wait()
        elif mode in ("paused", "suspended"):
            await inv.run()
            if mode == "paused":
                await inv.pause()
        cancelled = await inv.cancel()
        if driving is not None:
            assert await driving is cancelled
        print(
            "R10c cancel",
            mode,
            summary(cancelled),
            "alive in event",
            alive,
            "alive after return",
            ref() is not None,
        )


async def r10c_scan(width, iterations):
    released = asyncio.Event()

    def published(ctx):
        released.set()

    async def body(value):
        if value == 0:
            await released.wait()
        return value + 1

    def more(ctx):
        return ctx.output < iterations

    def done(ctx):
        return ctx.output == iterations

    peers = [f"p{i}" for i in range(width)]
    op = Operator("id", identity)
    graph = Workflow(
        "scan",
        (
            Node("start", op),
            Node("loop", Operator("body", body)),
            Node("exit", op),
            Node("park", Operator("park", parked, continuations={"done": finish})),
            Node("join", op, input_mapping=join),
            *(
                Node(peer, op, output_binding=published if peer == peers[-1] else None)
                for peer in peers
            ),
        ),
        (
            Edge("enter", "start", "loop"),
            Edge("wait", "start", "park"),
            Edge("repeat", "loop", "loop", more),
            Edge("exit", "loop", "exit", done),
            Edge("park-join", "park", "join"),
            *(Edge(f"in-{peer}", "start", peer) for peer in peers),
            *(Edge(f"out-{peer}", peer, "join") for peer in peers),
        ),
    )
    inv = Invocation(graph, input=0)
    visits = []

    def observe(s, delta):
        if delta.closed_boundaries:
            visits.append(
                (len(s.boundaries), len(s.resolutions), len(s.loop_failed_entries))
            )

    if not width:
        released.set()
    async with asyncio.timeout(2):
        with deltas(observe):
            first = await inv.run()
        [sid] = first.state.suspensions
        last = await inv.resume({sid: 2})
    print(
        "R10c scan",
        width,
        iterations,
        "closing",
        len(visits),
        "pre-apply residence sums",
        tuple(map(sum, zip(*visits, strict=True))),
        "resolution sizes",
        Counter(v[1] for v in visits),
        summary(last),
    )


async def main():
    for source in ("runtime-sink", "user-sink", "user-mapper"):
        await r7(source)
    for action, initial in (
        ("pause", False),
        ("pause", True),
        ("run", False),
        ("run", True),
    ):
        await r8(action, initial)
    await r10a()
    for state in (False, True):
        await r10b(state)
    for mode in ("created", "suspended", "paused", "running"):
        await r10c_cancel(mode)
    for width, iterations in ((0, 32), (128, 32), (512, 32), (128, 128)):
        await r10c_scan(width, iterations)


if __name__ == "__main__":
    r9()
    asyncio.run(main())
```

</details>

<details>
<summary>Compiler 与 Executor R11–R16 · executor.py</summary>

```python executor.py
import asyncio
import inspect
import time
import weakref
from collections.abc import AsyncIterator, Iterator
from functools import partial

from autoagent.core import (
    Node,
    Operator,
    RuntimeAPI,
    Stream,
    RetryPolicy,
    TimeoutPolicy,
    UnitTimeoutError,
    UserEvents,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    Invocation,
)
from runtime import Sink, Sum, chunks, single, spec
from scheduler import identity, summary


async def execute(graph, value=3, sink=None):
    try:
        ir = WorkflowCompiler().compile(graph)
    except WorkflowCompileError as exc:
        return ("compile", exc.code, str(exc))
    return summary(
        await asyncio.wait_for(Invocation(ir, input=value, event_sink=sink).run(), 2)
    )


async def r11():
    class AsyncCallable:
        async def __call__(self, value):
            return value + 1

    class GenCallable:
        def __call__(self, value):
            yield value

    class AsyncGenCallable:
        async def __call__(self, value):
            yield value

    class BoundAsync:
        async def __call__(self, offset, value):
            return offset + value

    class BoundGen:
        def __call__(self, offset, value):
            yield offset + value

    async def ordinary(a, b, value):
        return a + b + value

    class AsyncHook:
        async def __call__(self, ctx):
            return ctx.invocation_input

    scope = {"Alias": list, "__name__": __name__}
    exec("async def invoke(self, value: 'Alias') -> 'Alias': return value", scope)
    foreign = type("Foreign", (), {"__call__": scope["invoke"]})()

    for label, handler, streamed in (
        ("async-direct", AsyncCallable(), False),
        ("async-partial", partial(BoundAsync(), 1), False),
        ("generator-direct", GenCallable(), True),
        ("generator-partial-with-stream", partial(BoundGen(), 1), True),
        ("generator-partial-without-stream", partial(GenCallable()), False),
        ("asyncgen-partial-with-stream", partial(AsyncGenCallable()), True),
        ("nested-routine-partial", partial(partial(ordinary, 1), 2), False),
        ("nested-object-partial", partial(partial(AsyncCallable())), False),
    ):
        graph = single(handler, **({"stream": Stream(Sum())} if streamed else {}))
        try:
            entry = WorkflowCompiler().compile(graph).nodes[0].entry
            ir_info = (entry.is_async, entry.stream_kind)
        except WorkflowCompileError as exc:
            ir_info = exc.code
        print("R11", label, ir_info, await execute(graph))

    for label, hook in (("direct", AsyncHook()), ("partial", partial(AsyncHook()))):
        print("R11 hook", label, await execute(single(identity, input_mapping=hook)))
    for label, handler in (("direct", foreign), ("partial", partial(foreign))):
        entry = WorkflowCompiler().compile(single(handler)).nodes[0].entry
        print("R11 annotation", label, entry.inputs)


async def r12():
    def default(value, *, factor=2):
        return value * factor

    def required(value, *, factor):
        return value * factor

    def positional(factor, value):
        return value * factor

    def hook(ctx, *, factor=2):
        return ctx.invocation_input * factor

    for label, handler in (
        ("optional-keyword", default),
        ("required-keyword", required),
        ("bound-keyword", partial(required, factor=3)),
        ("bound-positional", partial(positional, 3)),
    ):
        print(
            "R12",
            label,
            str(inspect.signature(handler)),
            await execute(single(handler)),
        )
    print("R12 hook", await execute(single(identity, input_mapping=hook)))


async def r13(attempt_at):
    seen = []
    active = []

    def check(where):
        try:
            api = RuntimeAPI.current()
            seen.append((where, api is active[0]))
            if attempt_at == where:
                api.suspend(request="unexpected", output=1)
        except Exception as exc:
            seen.append((where, type(exc).__name__, str(exc)))
            if attempt_at == where:
                raise

    def generator(value) -> Iterator[int]:
        active.append(RuntimeAPI.current())
        check("generator")
        yield value

    class Reducer(Sum):
        def initial(self, ctx):
            return 0  # The generator has not started yet.

        def add(self, ctx, state, chunk):
            check("reducer.add")
            return super().add(ctx, state, chunk)

        def finish(self, ctx, state):
            check("reducer.finish")
            return state

    def mapper(ctx):
        check("chunk-mapper")
        return spec(ctx)

    def user(event):
        check("chunk-sink")

    def binding(ctx):
        check("output-binding")

    def initial(ctx):
        try:
            active.append(RuntimeAPI.current())
            seen.append(("reducer.initial", True))
        except Exception as exc:
            seen.append(("reducer.initial", type(exc).__name__))
        return 0

    reducer = Reducer()
    reducer.initial = initial
    graph = single(
        generator,
        stream=Stream(reducer),
        output_binding=binding,
        user_events=UserEvents(chunk=mapper),
    )
    sink = Sink(user=user)
    print(
        "R13",
        attempt_at,
        await execute(graph, sink=sink),
        seen,
        "delivered",
        len(sink.messages),
    )


async def r14_close(asynchronous, invalid_async_close):
    calls = []

    class Dual:
        def __init__(self, value):
            self.items = iter((value,))

        def __iter__(self):
            calls.append("iter")
            return self

        def __next__(self):
            return next(self.items)

        def __aiter__(self):
            calls.append("aiter")
            return self

        async def __anext__(self):
            try:
                return next(self.items)
            except StopIteration:
                raise StopAsyncIteration from None

        def close(self):
            calls.append("close")

        async def aclose(self):
            calls.append("aclose")

    if invalid_async_close:

        async def aclose(self, required):
            calls.append("aclose-with-arg")

        Dual.aclose = aclose

    def sync(value) -> Iterator[int]:
        return Dual(value)

    def async_(value) -> AsyncIterator[int]:
        return Dual(value)

    graph = single(async_ if asynchronous else sync, stream=Stream(Sum()))
    print("R14 close", asynchronous, invalid_async_close, await execute(graph), calls)


async def r14_iter(asynchronous, failure):
    attempts = []

    class Source:
        def __init__(self, value):
            self.value = value
            self.available = True

        def __iter__(self):
            return self.open()

        def __aiter__(self):
            return self.open()

        def open(self):
            if len(attempts) == 1 and failure is not None:
                if isinstance(failure, type):
                    raise failure("business iterator initialization")
                return []  # Not an iterator.
            return self

        def __next__(self):
            if not self.available:
                raise StopIteration
            self.available = False
            return self.value

        async def __anext__(self):
            try:
                return next(self)
            except StopIteration:
                raise StopAsyncIteration from None

    def sync(value) -> Iterator[int]:
        attempts.append(value)
        return Source(value)

    def async_(value) -> AsyncIterator[int]:
        attempts.append(value)
        return Source(value)

    graph = single(
        async_ if asynchronous else sync,
        stream=Stream(Sum()),
        retry=RetryPolicy(2, retry_on=(TypeError, ValueError)),
    )
    print(
        "R14 iter",
        asynchronous,
        getattr(failure, "__name__", failure),
        await execute(graph),
        "attempts",
        len(attempts),
    )


async def r15(slow, protocol):
    calls = []
    returns = []

    async def forbidden():
        return 42

    class Reducer(Sum):
        def add(self, ctx, state, chunk):
            calls.append(chunk)
            if slow:
                stamp = time.monotonic_ns()
                time.sleep(0.045)  # Intentional deadline crossing, not a race.
                returns.append(time.monotonic_ns() - stamp)
            if protocol:
                return forbidden()
            raise ValueError("business reducer failure")

    sink = Sink()
    graph = single(
        chunks,
        stream=Stream(Reducer()),
        timeout=TimeoutPolicy(0.015),
        retry=RetryPolicy(2, retry_on=(UnitTimeoutError,)),
    )
    result = await execute(graph, sink=sink)
    print(
        "R15",
        slow,
        protocol,
        result,
        "calls",
        len(calls),
        "blocking_ns",
        returns,
        [
            (
                event.payload.get("attempt"),
                event.payload.get("will_retry"),
                event.payload["error"].phase,
            )
            for event in sink.events
            if event.event_type == "OperatorCallFailed"
        ],
    )


async def r16(asynchronous, mapped, retry=False):
    calls = []
    references = []

    class Cursor:
        def __init__(self, value):
            self.item = value
            self.broken = retry and len(references) == 1

        def __iter__(self):
            calls.append("cursor.iter")
            return self

        def __aiter__(self):
            calls.append("cursor.aiter")
            return self

        def __next__(self):
            if self.broken:
                raise ValueError("retry this iterator")
            if self.item is None:
                raise StopIteration
            value, self.item = self.item, None
            return value

        async def __anext__(self):
            try:
                return next(self)
            except StopIteration:
                raise StopAsyncIteration from None

        def close(self):
            calls.append("cursor.close")

    class Wrapper:
        def __init__(self, value):
            self.value = value

        def __iter__(self):
            calls.append("wrapper.iter")
            return Cursor(self.value)

        def __aiter__(self):
            calls.append("wrapper.aiter")
            return Cursor(self.value)

        def close(self):
            calls.append("wrapper.close")

    def sync(value) -> Iterator[int]:
        item = Wrapper(value)
        references.append(weakref.ref(item))
        return item

    def async_(value) -> AsyncIterator[int]:
        item = Wrapper(value)
        references.append(weakref.ref(item))
        return item

    options = {"user_events": UserEvents(chunk=spec)} if mapped else {}
    graph = single(
        async_ if asynchronous else sync,
        stream=Stream(Sum()),
        retry=RetryPolicy(2) if retry else None,
        **options,
    )
    print(
        "R16 iter",
        asynchronous,
        mapped,
        retry,
        await execute(graph, sink=Sink()),
        calls,
        "wrappers alive",
        [ref() is not None for ref in references],
    )


async def main():
    await r11()
    await r12()
    for attempt_at in (None, "reducer.add", "chunk-mapper", "chunk-sink"):
        await r13(attempt_at)
    for asynchronous in (False, True):
        await r14_close(asynchronous, False)
        await r14_iter(asynchronous, TypeError)
        await r14_iter(asynchronous, ValueError)
        await r14_iter(asynchronous, "bad-return")
        for mapped in (False, True):
            await r16(asynchronous, mapped)
        await r16(asynchronous, True, retry=True)
    await r14_close(False, True)
    for slow, protocol in ((False, True), (True, True), (True, False)):
        await r15(slow, protocol)

    async def invalid(ctx):
        return ctx.invocation_input

    for label, graph in (
        ("input-mapping", single(identity, input_mapping=invalid)),
        ("output-binding", single(identity, output_binding=invalid)),
        (
            "condition",
            Workflow(
                "diagnostic",
                (
                    Node("left", Operator("left", identity)),
                    Node("right", Operator("right", identity)),
                ),
                (Edge("named-edge", "left", "right", invalid),),
            ),
        ),
    ):
        print("R16 diagnostic", label, await execute(graph))


if __name__ == "__main__":
    from autoagent.core import Edge

    asyncio.run(main())
```

</details>
