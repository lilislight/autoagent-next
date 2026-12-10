# Phase 4.1 — Node & Edge Settlement Semantics

## 1. 目标与范围

以 Phase 3 验收源码 `4892ff66e971eb66c59f6baa20a2b15babdcaddf` 为基线（归档文档 `b2cb31f8b83b222306b7e13d6e2a46754b4207fe`），修正 Node 完成与 Edge/调度结算的语义。遵守根目录 AGENTS.md、DESIGN 和 DEC-022。历史需求与本次明确变化冲突时以本增量契约为准，其余保留。

本阶段先解决现有 Core 缺陷，不实现 Runtime Event、User Event、Sink、State Operation、Checkpoint、Recovery、Fork 或其他 Phase 4 功能。不是 Scheduler 重写，也不新增 FailurePolicy；按负责人补充确认，现有三种策略应作用于独立 Edge 失败，修正 continue_running_branch 下原来整组出边失败的行为。

## 2. 已确认的源码问题

基线 `runtime/runtime.py` 中：

- `_complete_node`（约 L699–727）在 Map 聚合后调用 `_finalize`，捕获其中的 ExecutionFailure 并统一调用 `_node_failed`。
- `_finalize`（约 L807–844）先提交 OutputBinding，再评估 outgoing Edge 的 Condition。Condition 抛异常或返回非 bool 会形成 phase=condition 的 ExecutionFailure，却被归为 Node failure。
- `RuntimeState.complete`（runtime/state.py）在 Scheduler 计算成功后同时更新 Occurrence 状态、出口/输出、Scope、依赖与清理。Node 的完成事实与路由成功耦合。
- `ErrorInfo` 与 `_failure_info` 可以定位 Node、Scope、phase、Unit 等，但没有独立 Edge 身份。
- DAG/Loop 的 failure planner 当前按源路由整体传播失败依赖。Loop planner 使用 terminal occurrence 及 active scope 计数处理关闭边界，并存在用于失败传播的内部索引，不能仅把失败分支替换为普通成功 complete 而破坏这些语义。

问题是业务计算和 Binding 已成功，但后续 Edge 错误可否定 Node 完成；未来记录系统也会被迫记录错误的 Node 生命周期。修复应发生在执行语义而不是日志表现层。

## 3. 目标结算语义

```text
Node 输入准备
  -> Unit / Attempt / Segment
  -> 聚合（如有）与最终输出校验
  -> OutputBinding 成功提交（如有）
  -> Node Completed
  -> Edge Condition / 路由评估（如策略允许）
  -> Scheduler 结算依赖、Join、Scope
```

### 3.1 Node

- 所有必要 Unit 成功、最终输出有效、OutputBinding（如有）成功提交后，Node 在逻辑上完成。没有 Binding 时以最终业务输出有效为完成边界；Map（包括空 Map）、Stream、Retry、Continuation 使用同一原则。
- Node 自身输入准备/契约、最终 Operator/Unit 失败、Aggregation、输出契约、Binding 失败仍为 Node failure；保持既有 Retry 范围、错误分类和失败传播。Binding 失败丢弃本次编辑。
- 后续 Edge Condition 失败、路由/调度错误不将已经完成的 Source Node 改为 failed 或 cancelled，不回滚业务完成事实或已提交 Binding。
- 不需要 NodeOutputReady 等补偿概念，不新增公开 Node 生命周期 API，也不要求 Core 长期保存 completed Occurrence。实现可使用同一同步结算函数或其他最小方案；必须具有明确可识别的逻辑完成边界，未来可在不改执行语义的情况下记录 NodeCompleted 后再记录 Edge 事件。

### 3.2 Edge 与调度

- Condition 读取已形成的 Node output、已提交的 Context，仍要求同步返回 bool。True/False 均为正常评估；没有 Condition 的边沿用默认选中行为。
- Condition 用户异常、非法返回值、既有 Hook 契约错误归属具体 Edge；不重试 Node、Unit 或 Condition，不因 Edge 失败重新执行 Operator 或 Binding。
- 每条实际评估的 Edge 独立形成选中（True 或无 Condition）、未选中（False）或失败的事实；未评估不是 False 或真实失败。按原有出边顺序评估，发生 Condition failure 时根据 FailurePolicy 决定是否继续。Edge 判断成功不等于后继已准入。
- fail_fast、continue_running_node 在首个 Condition failure 确认后停止该源剩余出边评估，不提交本轮尚未结算的成功路由，不准入新 Node；保留先前已经确认的成果与策略允许的工作。continue_running_branch 继续评估其他出边，结算真实成功选边、正常不选边及失败边，使成功且依赖合法的后继继续执行；每条实际失败 Edge 分别记录一次真实错误。允许在同一同步结算中收集结果、统一规划并提交，不要求逐边物理 commit、提前准入或新增 Task。无失败路径保持既有评估顺序、路由和调度语义。
- LoopControlError 仍是独立 Invocation 级调度错误，按既有规则终止与清理，不归类为 Edge Condition error，也不经过 Node/Edge FailurePolicy。真正 Stall、NoOutput、内核缺陷、native cancellation 的语义不变。后续调度错误不否定已经完成的 Node。

## 4. FailurePolicy 与错误归属

Condition failure 是真实确认的执行错误，触发既有 FailurePolicy。Node 完成与 Edge 失败分别结算；continue_running_branch 的独立分支包括同一已完成 Node 的其他成功出边。

| 策略 | Edge Condition 失败后的行为 |
| --- | --- |
| fail_fast | 首次失败后停止剩余出边评估及新准入，不激活本轮成功边后继，取消并清理其他未完成工作（含挂起/待消费响应），保留已完成源 Node 与已提交成果 |
| continue_running_node | 首次失败后停止剩余出边评估及新 Node 准入，不激活本轮成功边后继；已开始的合法 Node 按原规则完成，后续不再路由，允许合法 Pause/Suspension |
| continue_running_branch | 继续评估其他出边；成功选边按真实依赖结算，False 正常不选，失败边传播失败依赖。阻止受影响 Join/Scope/后继工作，独立合法分支（含同源成功边）继续；保留已完成源 Node 事实 |

在 continue_running_branch 下不再仅因某条 Edge 失败就将同一 Source 的所有出边标记失败。Join 仍遵守原依赖规则：有失败依赖的后继不能仅因另一条入边选中就执行；没有失败依赖且满足正常准入条件的成功分支应继续。Loop 继续遵守现有失败 Scope 与边界传播语义：受实际失败影响的 Scope 不得非法进入下一轮、正常跨失败边界退出或切换兄弟 Scope，仍允许当前轮次及独立 Scope 中依赖合法的工作完成；失败不能被当作正常 False 而产生伪造 LOOP_NO_ROUTE 或错误关闭。由实际失败边及其依赖影响决定传播范围，不把 Source completed 视为 Node failure，不无条件禁止同源成功边，也不无条件激活依赖不完整的后继。保留共享 Header、跨 Scope、Join 和真实 LoopControlError 规则；不要以新增拓扑限制规避混合路由结算。

未评估、未提交、派生失败、正常 Skip 与取消不产生伪业务 ErrorInfo。实际评估失败的每条 Edge 各记录一次，按确认顺序保留；不吞掉后续合法评估的真实错误。内部用于传播失败的索引不得把路由/依赖失败等同于 Source Node 的业务失败。

ErrorInfo/InvocationResult 继续提供真实确认错误，保持原有 type、message、phase（Condition 仍为 condition）、code、unit_index、scope 及兼容的来源定位。为 Condition error 提供独立、明确的 Edge ID（建议在 ErrorInfo 增加可选 edge_id 字段，保留现有字段及其调用兼容性）；node_id 如保留用于 Source Node 定位，不代表该 Node failed。其他错误不应伪造 Edge ID。不要求新增公开 ErrorKind、EdgeResult 或完整 Edge 生命周期对象；具体内部异常传递与数据结构由实现决定。

## 5. 状态、控制与性能约束

- 保持单一 caller drive、Control Matrix、Watch 四类公开通知、稳定边界 Result 与 live view 的原有语义。逻辑完成边界不自动成为 Pause、Cancel、Suspension 或 Recovery 边界，不增加强制 await/yield 或执行 Task。
- 正常 Source Node 完成与路由所需 output 仍须保留至真实消费者完成；路由失败后没有消费者的中间输出应及时释放，不能为未来 Trace 保留历史。结构出口输出与已提交错误按现有规则发布；不得把普通中间 Node output 新增为 InvocationResult.outputs。
- 保持成功 Binding 的 Context 提交与隔离；Condition 失败不回滚。后续合法健康工作读到的 Context 语义不变。
- Scope active count、Occurrence retirement、ready/runnable、依赖和输出消费者仅按真实进度结算一次。注意 Loop planner 依赖 terminal occurrence 及现有活跃计数的计算，不得因提前物理退役、重复 decrement、错误失败标记导致提前关闭 Scope、遗漏 Join、重复执行或错误 Stall。
- 保留已确认的错误和正常输出、失败/暂停/取消优先级及清理；不新增无必要状态、拷贝、全图扫描或历史。保持 Phase 3.1 热路径优化及 Phase 3.2 交互行为。不得为了将来记录日志提前重构为 Event 驱动执行。

## 6. 回归测试与验收

基于真实行为添加必要测试，保留既有有效测试，不要求特定函数拆分或数据结构。由于当前公开 Result 没有 Node 历史，不为测试新增公开 API；可在合理的内部结算边界使用针对性测试证明 Source completed 与 Edge failure 的独立事实，不能只验证最终 Invocation failed 或仅更改错误字符串。

- 正常 Node 成功、Condition True/False、无 Condition、多个出边；明确证明 Node 完成先于 Condition 评估，Condition 读取最终 output 与已提交 Context。
- Condition 用户异常、非 bool/非法 deferred return 等既有契约失败：Source 完成不被改写、实际失败 Edge ID 与 Scope/Source 可定位，仅一个真实错误；Operator/Binding 无重复执行或 Retry。多个出边先成功后失败、先失败后成功、多个失败与 False/无 Condition 混合：验证三种策略下评估顺序、停止或继续、真实错误数量及 Edge ID。fail_fast/continue_running_node 不激活本轮尚未提交的成功边后继；continue_running_branch 允许依赖合法的同源成功后继执行，不将失败边误作 False。
- Node 自身 Binding、Aggregation、输出契约或最终执行失败仍为 Node failure；失败 Binding 不提交，后续 Edge 不评估。普通、Map（含空 Map）及代表性 Stream/Continuation 完成边界一致。
- 三种 FailurePolicy 下的独立并行分支、Join 和已挂起/已接受 Response 的合法工作；保留策略规定的剩余工作许可、已提交结果及 Watch 错误通知；验证成功边与失败边汇入同一 Join 时不会错误执行 Join，独立成功分支仍可执行；避免伪造下游错误或错误 Stall。
- Loop/共享 Header/嵌套 Scope 的代表性混合成功/失败出边，验证合法当前轮次分支和独立 Scope 继续、失败边界正确传播、不非法回环/退出、Scope 关闭与消费者清理；既有 LoopControlError 测试保留，验证后续调度错误不改写已完成源 Node，并保留原终止策略。
- 检查取消、暂停、失败清理和无消费者的大中间输出释放；正常调度及 eager Task Factory 下不引入新的准入、重复执行或数据驻存问题。

执行定向测试（含 failure policy、execution、loop、context、interaction、invocation 等受影响覆盖）、Core 全量及相关 lint/format；涉及公开错误信息兼容与主要结算热路径，按 AGENTS.md 执行 workspace/isolated Core 与 build 验证。使用 Phase 3 验收源码作为同环境对照，选择已有普通链、Join、Loop、Map 等代表性负载进行多次性能比较，范围与实际改动相称；如修改广泛则扩展核心矩阵。归档新的正式原始测量至 `benchmarks/phase4.1-settlement-semantics/`，不覆盖旧结果，不用任意阈值替代正确性。

提交中文 `docs/reports/REPORT-PHASE4.1.md`，说明实际修复、兼容性、测试、性能/驻存证据与未验证事项。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP 或 requirements/reviews；如发现混合出边结算与既有 Loop/Join 或 FailurePolicy 契约存在未定义冲突，报告具体冲突与候选方案，交由负责人确认，不能自行引入新语义。实现完成后提交 core 分支并交 Review Agent 审查；不启动其他 Phase 4 功能。
